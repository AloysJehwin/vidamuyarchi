"""What differs between applicant tracking systems: how to reach the form, which hosts it may load, what its
submit and next buttons say, and what success looks like. Anything not listed falls back to GENERIC."""
import re
from urllib.parse import urlparse


class Adapter:
    name = "generic"
    hosts = ()
    # "Apply"/"Apply now" opens a form; it is never treated as the final submit.
    submit = re.compile(r"^\s*(submit( (my |your )?application)?|send application|finish|complete( application)?)\s*$", re.I)
    next = re.compile(r"^\s*(next|continue|save (and|&) continue|proceed)\s*$", re.I)
    open_form = re.compile(r"^\s*(apply( for this job| now| to this job)?|i'?m interested)\s*$", re.I)
    success = re.compile(r"thank you for (applying|your application|your interest)|application (has been )?"
                         r"(received|submitted)|we('| ha)ve received your application|successfully (submitted|applied)",
                         re.I)

    def form_url(self, job):
        return job.get("apply_url") or job.get("url")

    def allowed_hosts(self, job):
        url_hosts = {urlparse(u).hostname for u in (job.get("apply_url"), job.get("url")) if u}
        extra = set((job.get("raw") or {}).get("hosts") or [])   # a portal's own domains, sign-in hosts
        return {h for h in url_hosts if h} | set(self.hosts) | extra

    def is_success(self, obs):
        return bool(self.success.search(obs.get("text", "")))

    def submit_button(self, obs):
        hits = [b for b in obs["buttons"] if not b.get("disabled") and self.submit.match(b["text"] or "")]
        typed = [b for b in hits if b.get("submit")]
        return (typed or hits or [None])[0]

    def next_button(self, obs):
        return next((b for b in obs["buttons"] if not b.get("disabled") and self.next.match(b["text"] or "")), None)

    def open_button(self, obs):
        return next((b for b in obs["buttons"] if self.open_form.match(b["text"] or "")), None)


class Greenhouse(Adapter):
    name = "greenhouse"
    hosts = ("boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io", "boards.eu.greenhouse.io")

    def form_url(self, job):
        # absolute_url often points at the company's own careers page, which wraps the form in an iframe, and the
        # hosted page redirects there when the board has a custom URL (Okta's redirect target was a 404).
        # The embed form never redirects and carries the same form.
        if job.get("board") and job.get("external_id") and job.get("board") != "trial":
            return f"https://job-boards.greenhouse.io/embed/job_app?for={job['board']}&token={job['external_id']}"
        return job.get("apply_url") or job.get("url")


class Lever(Adapter):
    name = "lever"
    hosts = ("jobs.lever.co", "jobs.eu.lever.co")
    submit = re.compile(r"^\s*submit application\s*$", re.I)

    def form_url(self, job):
        url = job.get("apply_url") or job.get("url") or ""
        return url if url.rstrip("/").endswith("/apply") else url.rstrip("/") + "/apply"


class Ashby(Adapter):
    name = "ashby"
    hosts = ("jobs.ashbyhq.com",)

    def form_url(self, job):
        url = job.get("apply_url") or job.get("url") or ""
        return url if url.rstrip("/").endswith("/application") else url.rstrip("/") + "/application"


ADAPTERS = {a.name: a for a in (Greenhouse(), Lever(), Ashby(), Adapter())}


def for_job(job):
    return ADAPTERS.get(job.get("ats") or "", ADAPTERS["generic"])
