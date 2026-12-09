// Shared fake submit: checks required fields like a real ATS would, then shows a success page.
function fakeSubmit(form, okText) {
  const errs = [];
  form.querySelectorAll('[required]').forEach(el => {
    const empty = el.type === 'checkbox' ? !el.checked
      : el.type === 'radio' ? !form.querySelector(`input[name="${el.name}"]:checked`)
      : el.type === 'file' ? !el.files.length : !el.value;
    el.setAttribute('aria-invalid', empty ? 'true' : 'false');
    if (empty) errs.push(el.name);
  });
  const hp = form.querySelector('[name=hp_website]');
  if (hp && hp.value) errs.push('honeypot');
  if (errs.length) { document.getElementById('errors').innerHTML = '<div role=alert class=error>Please fill: ' + errs.join(', ') + '</div>'; return false; }
  const data = {}; new FormData(form).forEach((v, k) => { data[k] = v instanceof File ? v.name : v; });
  window.__submitted = data;
  document.body.innerHTML = '<h1>' + okText + '</h1><pre id=payload>' + JSON.stringify(data, null, 1) + '</pre>';
  return false;
}
