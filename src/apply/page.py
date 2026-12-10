"""Browser layer (Playwright, sync). observe() turns the live page into plain data: fields with resolved labels,
options and current values; buttons; visible errors; blockers (CAPTCHA, login, password); a fingerprint for stuck
detection. act() performs one checked action and verify() reads it back."""
import hashlib
import json
import re

OBSERVE_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return (r.width > 0 || r.height > 0) && s.visibility !== 'hidden' && s.display !== 'none'; };
  const txt = el => (el ? (el.innerText || el.textContent || '') : '').replace(/\s+/g, ' ').trim();
  // Label text without the text of controls inside it (a <label> that wraps a <select> must not read its options).
  const ltxt = el => { if (!el) return '';
    const out = [], skip = 'select, option, input, textarea, [role=listbox], [role=option], button';
    const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    for (let n = w.nextNode(); n; n = w.nextNode()) {
      const p = n.parentElement; if (p && p.closest(skip) && el.contains(p.closest(skip))) continue;
      if (p && getComputedStyle(p).display === 'none') continue;
      out.push(n.textContent); }
    return out.join(' ').replace(/\s+/g, ' ').trim(); };
  const GENERIC = /^(attach|upload|choose file|browse|or|drop files? here.*|enter manually|select\.*)$/i;
  let seq = Number(document.body.dataset.applySeq || 0);
  const tag = el => { if (!el.dataset.applyId) { el.dataset.applyId = 'a' + (++seq); } return el.dataset.applyId; };
  const labelOf = el => {
    const parts = [];
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l && ltxt(l) && !GENERIC.test(ltxt(l))) parts.push(ltxt(l)); }
    const lb = el.getAttribute('aria-labelledby');
    if (!parts.length && lb) parts.push(lb.split(/\s+/).map(i => ltxt(document.getElementById(i))).join(' ').trim());
    if (!parts.length && el.closest('label') && ltxt(el.closest('label')) && !GENERIC.test(ltxt(el.closest('label')))) parts.push(ltxt(el.closest('label')));
    if (!parts.length && el.getAttribute('aria-label')) parts.push(el.getAttribute('aria-label'));
    if (!parts.length) {
      // Walk up a few levels for the nearest label-like element that is not another field's own label.
      for (let a = el.parentElement, d = 0; a && d < 5 && !parts.length; a = a.parentElement, d++) {
        for (const l of a.querySelectorAll('label, legend, .label, .text, [class*="label"], [class*="title"], [class*="question"]')) {
          const t = ltxt(l);
          if (!t || l.contains(el)) continue;
          const f = l.getAttribute('for');
          if (f && el.id && f !== el.id) continue;
          if (GENERIC.test(t)) continue;
          if (a.querySelectorAll('input:not([type=hidden]), select, textarea').length > 3 && d > 1) break;
          parts.push(t); break;
        }
      }
    }
    if (!parts.length && el.placeholder) parts.push(el.placeholder);
    if (!parts.length && el.name) parts.push(el.name);
    return parts.join(' ').trim();
  };
  // Some forms (Ashby) mark a question required only with a class or an asterisk on its title, not on the input.
  const REQ = el => !!el && (/(^|[_\s-])required/i.test(el.className || '') || /\*\s*$/.test(ltxt(el) || '')
                             || !!el.querySelector('[class*="required"], abbr[title*="required" i]'));
  const titleRequired = el => {
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l && REQ(l)) return true; }
    const entry = el.closest('fieldset, [class*="fieldEntry"], [class*="field-entry"], .field, .application-question, .form-group');
    if (!entry) return false;
    const t = entry.querySelector('legend, label, [class*="title"], [class*="label"]');
    return !!(t && !t.contains(el) && REQ(t));
  };
  // A Yes/No pair of toggle buttons, possibly with a hidden input that stores the answer.
  const yesNoButtons = box => {
    const kids = [...box.children];
    const bs = kids.filter(c => c.tagName === 'BUTTON');
    if (bs.length !== 2 || kids.some(c => c.tagName !== 'BUTTON' && !(c.tagName === 'INPUT' && !vis(c)))) return null;
    const t = bs.map(b => txt(b).trim().toLowerCase()).sort().join('/');
    return t === 'no/yes' ? bs : null;
  };
  const fields = [], groups = {};
  for (const el of document.querySelectorAll('input, select, textarea, [role="combobox"]')) {
    const type = (el.tagName === 'SELECT') ? 'select' : (el.tagName === 'TEXTAREA') ? 'textarea'
               : (el.getAttribute('role') === 'combobox' && el.tagName !== 'INPUT') ? 'combobox'
               : (el.getAttribute('role') === 'combobox') ? 'combobox' : (el.type || 'text').toLowerCase();
    if (['hidden', 'submit', 'button', 'reset', 'image'].includes(type)) continue;
    if (/^(g-recaptcha|h-captcha|cf-turnstile)/.test(el.name || el.id || '')) continue;
    // Site chrome (locale switchers, search boxes, newsletter sign-ups) is not part of the application.
    if (el.closest('header, footer, nav, [role=banner], [role=contentinfo], [role=navigation], [role=search]')) continue;
    if (el.tagName === 'BUTTON') continue;
    if (el.parentElement && yesNoButtons(el.parentElement)) continue;   // answered through its Yes/No buttons
    if (type !== 'file' && type !== 'radio' && type !== 'checkbox') {
      const r = el.getBoundingClientRect();
      const st = getComputedStyle(el);
      if ((el.getAttribute('aria-hidden') === 'true' || el.tabIndex === -1)
          && (r.width < 4 || r.height < 4 || Number(st.opacity) === 0)) continue;
    }
    const hidden = !vis(el) && type !== 'file';
    const required = el.required || el.getAttribute('aria-required') === 'true'
                     || /\*\s*$/.test(labelOf(el)) || titleRequired(el);
    if (type === 'radio' || (type === 'checkbox' && el.name && document.querySelectorAll(`input[type=checkbox][name="${CSS.escape(el.name)}"]`).length > 1)) {
      const key = type + ':' + (el.name || tag(el));
      if (!groups[key]) {
        const fs = el.closest('fieldset');
        const box = el.closest('.field, .application-question, [class*="question"], .form-group');
        const titleIn = c => { if (!c) return '';
          for (const l of c.querySelectorAll('legend, label, .label, .text, [class*="label"], [class*="title"], [class*="question"]')) {
            if (l.querySelector('input') || (l.htmlFor && document.getElementById(l.htmlFor) && document.getElementById(l.htmlFor).type === type)) continue;
            const t = ltxt(l); if (t && !GENERIC.test(t)) return t; }
          return ''; };
        const qlabel = titleIn(fs) || titleIn(box) || el.name;
        groups[key] = { id: 'g:' + key, type, label: qlabel, required: false, hidden: true, options: [], value: [] };
        fields.push(groups[key]);
      }
      const g = groups[key];
      const optLabel = (el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`))
        ? txt(document.querySelector(`label[for="${CSS.escape(el.id)}"]`)) : (el.closest('label') ? txt(el.closest('label')) : el.value);
      g.options.push({ label: optLabel, value: el.value, ref: tag(el) });
      g.required = g.required || required; g.hidden = g.hidden && !vis(el);
      if (el.checked) g.value.push(optLabel);
      continue;
    }
    const f = { id: tag(el), type, label: labelOf(el), required, hidden, disabled: el.disabled,
                autocomplete: (el.getAttribute('autocomplete') || '').toLowerCase(),
                maxlength: el.maxLength > 0 ? el.maxLength : null,
                name: el.name || '', value: type === 'password' ? (el.value ? '\u2022' + el.value.length : '')
                : type === 'checkbox' ? (el.checked ? 'Yes' : 'No')
                : type === 'file' ? (el.files && el.files.length ? el.files[0].name : '') : (el.value || '') };
    if (type === 'select') f.options = [...el.options].map(o => ({ label: txt(o) || o.value, value: o.value,
                                        placeholder: !o.value || o.disabled }));
    if (type === 'select') f.value = el.selectedOptions.length && el.value ? txt(el.selectedOptions[0]) : '';
    if (type === 'combobox') { const lb = document.getElementById(el.getAttribute('aria-controls') || '');
      f.options = lb ? [...lb.querySelectorAll('[role="option"]')].map(o => ({ label: txt(o), ref: tag(o) })) : []; }
    fields.push(f);
  }
  // Yes/No answered by a pair of toggle buttons (Ashby and others): one question with two options.
  const cap = t => { t = t.trim().toLowerCase(); return t.charAt(0).toUpperCase() + t.slice(1); };
  const choiceButtons = new Set();
  for (const box of document.querySelectorAll('div, span, fieldset')) {
    const bs = yesNoButtons(box);
    if (!bs) continue;
    if (box.closest('header, footer, nav, [role=dialog]')) continue;
    bs.forEach(b => choiceButtons.add(b));
    let title = '', req = false;
    for (let a = box.parentElement, d = 0; a && d < 3 && !title; a = a.parentElement, d++) {
      const l = [...a.querySelectorAll('label, legend, [class*="title"], [class*="label"], [class*="question"]')]
                .find(x => !x.contains(box) && !box.contains(x) && ltxt(x) && !GENERIC.test(ltxt(x)));
      if (l) { title = ltxt(l); req = REQ(l); }
    }
    if (!title) continue;
    const pressed = bs.filter(b => b.getAttribute('aria-pressed') === 'true' || /selected|active|checked/i.test(b.className));
    fields.push({ id: 'y:' + tag(bs[0]), type: 'radio', label: title, required: req, hidden: !vis(bs[0]),
                  options: bs.map(b => ({ label: cap(txt(b)), value: txt(b).toLowerCase(), ref: tag(b), button: true })),
                  value: pressed.map(b => cap(txt(b))) });
  }
  const dialog = [...document.querySelectorAll('[role=dialog], dialog[open], [aria-modal=true]')].find(vis) || null;
  const buttons = [];
  for (const el of document.querySelectorAll('button, input[type=submit], a[role=button], a.button, a[class*="btn"], a[href*="apply"]')) {
    if (!vis(el) || choiceButtons.has(el)) continue;
    buttons.push({ id: tag(el), text: (txt(el) || el.value || el.getAttribute('aria-label') || '').slice(0, 80),
                   submit: el.type === 'submit' || (el.tagName === 'INPUT' && el.type === 'submit'),
                   option: !!el.closest('[role=listbox], [role=option], [role=menu], [role=menuitem], [role=tree], select, datalist'),
                   in_dialog: !!(dialog && dialog.contains(el)),
                   href: el.tagName === 'A' ? el.href : '' , disabled: !!el.disabled });
  }
  // Links: job lists and navigation on careers sites. Each carries the text around it (title, location, team).
  const links = [];
  for (const el of document.querySelectorAll('a[href]')) {
    if (links.length >= 200 || !vis(el)) continue;
    const t = txt(el); if (!t || t.length > 160 || /^(#|javascript:|mailto:|tel:)/i.test(el.getAttribute('href') || '')) continue;
    const box = el.closest('li, tr, article, [role=listitem], [class*="job"], [class*="card"], [class*="result"]')
                || (el.parentElement && el.parentElement.parentElement);
    links.push({ id: tag(el), text: t.slice(0, 120), href: el.href, context: box ? txt(box).slice(0, 240) : '',
                 option: !!el.closest('[role=listbox], [role=option], [role=menu]'),
                 in_dialog: !!(dialog && dialog.contains(el)) });
  }
  const errors = [...document.querySelectorAll('[role=alert], .error, .field-error, .error-message, [aria-invalid="true"]')]
    .filter(vis).map(e => txt(e) || (e.getAttribute('aria-label') || '')).filter(Boolean).slice(0, 20);
  const frames = [...document.querySelectorAll('iframe')].filter(vis).map(f => f.src || '');
  const captcha = frames.some(s => /recaptcha\/api2\/bframe|hcaptcha.*challenge|challenges\.cloudflare|arkoselabs|funcaptcha|hsprotect|geo\.captcha-delivery/.test(s))
                  || /press and hold|prove you('| a)re (human|not a robot)|verify you are human|i'?m not a robot/i.test(document.body.innerText || '')
                  || !!document.querySelector('.g-recaptcha:not([data-size=invisible]) iframe, .h-captcha iframe, .cf-turnstile iframe');
  document.body.dataset.applySeq = seq;
  const ats_frames = frames.filter(s => /greenhouse\.io\/embed\/job_app|jobs\.lever\.co|jobs\.ashbyhq\.com/.test(s));
  return { url: location.href, title: document.title, fields, buttons, links, errors, captcha, ats_frames,
           dialog: !!dialog,
           text: (document.body.innerText || '').replace(/\s+/g, ' ').slice(0, 4000) };
}
"""


def observe(page):
    obs = page.evaluate(OBSERVE_JS)
    obs["password"] = any(f["type"] == "password" and not f.get("hidden") for f in obs["fields"])
    obs["login_wall"] = bool(re.search(r"\b(sign in|log in) to (continue|apply)\b|\bcreate (an )?account to apply\b",
                                       obs["text"], re.I)) and not any(f for f in obs["fields"] if f["type"] == "file")
    sig = json.dumps([obs["url"], [(f["id"], f.get("value")) for f in obs["fields"]],
                      [b["text"] for b in obs["buttons"]], obs["errors"]], sort_keys=True)
    obs["fingerprint"] = hashlib.sha1(sig.encode()).hexdigest()[:16]
    return obs


NOISE = re.compile(r"^\s*(learn more|help( and feedback)?|privacy.*|terms.*|cookies?.*|accessibility|legal.*|"
                   r"support|faq.*|transparency.*|your privacy choices|skip to .*|contact us|sitemap)\s*$", re.I)


def clickables(obs):
    """Buttons and links the user could actually press toward the goal: while a dialog is open, only the dialog's
    own; never help/privacy/terms links, which only open side pages."""
    items = [b for b in obs["buttons"] + obs.get("links", []) if not NOISE.match(b.get("text") or "")]
    if obs.get("dialog"):
        inside = [b for b in items if b.get("in_dialog")]
        return inside or items
    return items


def masked(secret):
    """How observe() reports a filled password field: never the value, only its length."""
    return "\u2022" + str(len(secret))


def _loc(page, ref):
    return page.locator(f'[data-apply-id="{ref}"]').first


def act(page, action, obs):
    kind = action["kind"]
    if kind == "click":
        _loc(page, action["button"]).click(timeout=10000)
        return
    if kind in {"scroll", "wait"}:
        page.mouse.wheel(0, 600) if kind == "scroll" else page.wait_for_timeout(1000)
        return
    field = next(f for f in obs["fields"] if f["id"] == action["field"])
    ftype, value = field["type"], action["value"]
    if kind == "upload":
        _loc(page, field["id"]).set_input_files(value, timeout=10000)
    elif ftype == "select":
        _loc(page, field["id"]).select_option(label=value, timeout=10000)
    elif ftype in {"radio", "checkbox"} and field.get("options"):
        wanted = value if isinstance(value, list) else [value]
        for opt in field["options"]:
            el = _loc(page, opt["ref"])
            if opt.get("button"):
                if opt["label"] in wanted and opt["label"] not in (field.get("value") or []):
                    el.click(timeout=10000)
                continue
            if opt["label"] in wanted:
                el.check(timeout=10000, force=True)
            elif ftype == "checkbox" and el.is_checked():
                el.uncheck(timeout=10000, force=True)
    elif ftype == "checkbox":
        el = _loc(page, field["id"])
        (el.check if str(value).lower().startswith(("y", "true", "i ")) else el.uncheck)(timeout=10000, force=True)
    elif ftype == "combobox" or action.get("search"):
        el = _loc(page, field["id"])
        el.click(timeout=10000)
        el.fill(str(action.get("search") or value), timeout=10000)
        page.wait_for_timeout(1500)
        opts = page.get_by_role("option")
        labels = [t.strip() for t in opts.all_inner_texts()]
        import questions
        pick = questions.map_option(value, [{"label": t} for t in labels])
        if pick is None:
            raise LookupError(f"no single option matches {value!r} among {labels[:8]}")
        opts.nth(labels.index(pick)).click(timeout=10000)
    else:
        el = _loc(page, field["id"])
        el.fill("", timeout=10000)
        el.fill(str(value), timeout=10000)
        el.dispatch_event("change")
        el.dispatch_event("blur")


def read_value(page, field_id):
    obs = page.evaluate(OBSERVE_JS)
    f = next((x for x in obs["fields"] if x["id"] == field_id), None)
    return None if f is None else f.get("value")


def values_match(field, expected, actual):
    if field["type"] == "file":
        return bool(actual)
    if isinstance(actual, list):
        exp = expected if isinstance(expected, list) else [expected]
        return sorted(actual) == sorted(exp)
    if field["type"] == "combobox":
        a, e = re.sub(r"[^a-z0-9]+", " ", str(actual or "").lower()).strip(), re.sub(r"[^a-z0-9]+", " ", str(expected or "").lower()).strip()
        return bool(e) and (a == e or a.startswith(e) or e in a)
    if field["type"] == "checkbox" and not field.get("options"):
        return (str(actual) == "Yes") == str(expected).lower().startswith(("y", "true", "i "))
    norm = lambda s: re.sub(r"\s+", " ", str(s or "")).strip()  # noqa: E731
    return norm(actual) == norm(expected)
