// Shared header derivation for the resume build and the cover-letter build.
//
// The letter and the resume travel as a pair, so the printed header (name,
// contact line, header right) must be identical in both — this module is the
// ONE derivation point. Do not copy these rules into another script: extend
// this one and let both builds import it.

// HTML-escape for values that go into the templates (all content comes from
// profile.yaml or from a file on disk — neither is trusted markup).
export const esc = (s) =>
  String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');

// The profile stores handles bare (no protocol — some boards reject one). The
// printed TEXT stays bare, but the href must be a real absolute URL or the
// link is a dead relative path, so give the href a scheme when one is absent.
export const hrefFor = (s) => {
  const v = String(s || '').trim();
  if (!v) return '';
  return /^[a-z][a-z0-9+.-]*:\/\//i.test(v) ? v : `https://${v}`;
};

// profile.yaml stores the phone dashed — strip non-digits, then format. Only a
// ten-digit number formats as xxx-xxx-xxxx (no parens, user preference); a
// shorter one from a half-filled profile, an extension, or another country
// prints AS WRITTEN rather than as a chopped-up guess like "555-014-2".
export function headerHtml(profile) {
  const id = profile.identity;
  const phoneDigits = String(id.phone || '').replace(/\D/g, '');
  const usDigits =
    phoneDigits.length === 11 && phoneDigits.startsWith('1')
      ? phoneDigits.slice(1)
      : phoneDigits;
  const phone =
    usDigits.length === 10
      ? `${usDigits.slice(0, 3)}-${usDigits.slice(3, 6)}-${usDigits.slice(6)}`
      : String(id.phone || '').trim();
  const headerRight = [esc(id.location), phone, `<b>${esc(id.email)}</b>`].join('<br>');
  // The left contact line is github / linkedin as real links, joined by a
  // separator; an absent field is dropped (no dangling dot, no empty anchor).
  const contactParts = [id.github, id.linkedin]
    .filter(Boolean)
    .map((v) => `<a href="${esc(hrefFor(v))}">${esc(v)}</a>`);
  const contactLine = contactParts.join('<span class="contact-sep">&middot;</span>');
  return { name: id.full_name, contactLine, headerRight };
}
