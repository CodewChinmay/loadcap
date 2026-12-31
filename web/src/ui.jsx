// Shared presentational pieces. No network code lives here.
import { Children, Component, createContext, Fragment, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { progressPct, SOURCE_LABEL, srcOf } from './format.js';
import { THEME_CHOICES, useTheme } from './theme.js';
import { createPortal } from 'react-dom';

export const Ctx = createContext(null);
// Touch screens say "Tap", mouse screens "Click"
export const TOUCH = typeof window !== 'undefined' && !!window.matchMedia
  && (window.matchMedia('(hover: none)').matches || window.matchMedia('(pointer: coarse)').matches);
export const useApp = () => useContext(Ctx);

// true at phone width (<= 640 px, where tables become stacked cards). Re-renders when the width crosses it.
export const PHONE_MQ = '(max-width: 640px)';
const phoneNow = () => typeof window !== 'undefined' && !!window.matchMedia && window.matchMedia(PHONE_MQ).matches;
export function usePhone(q = PHONE_MQ) {
  const [m, setM] = useState(() => (q === PHONE_MQ ? phoneNow() : typeof window !== 'undefined' && !!window.matchMedia && window.matchMedia(q).matches));
  useEffect(() => {
    if (typeof window === 'undefined' || !window.matchMedia) return undefined;
    const mq = window.matchMedia(q);
    const on = () => setM(mq.matches);
    on();
    if (mq.addEventListener) mq.addEventListener('change', on); else mq.addListener(on);
    return () => { if (mq.removeEventListener) mq.removeEventListener('change', on); else mq.removeListener(on); };
  }, [q]);
  return m;
}

// Status pill: colour + always a text label.
export function Pill({ tone = 'neutral', children, title }) {
  return (
    <span className={`pill pill-${tone}`} title={title}>
      <span className="pill-dot" aria-hidden="true" />
      {children}
    </span>
  );
}

// Who wrote a row, when it isn't the agent. `plain`: the agent as muted text, so that a table's column is never blank. `always`: the agent's chip too.
export function SourceTag({ source, plain = false, system = false, always = false }) {
  const s = system ? 'system' : srcOf(source);
  if (s === 'agent' && !always) return plain ? <span className="src-plain">Agent</span> : null;
  return <span className={`src src-${s}`}>{SOURCE_LABEL[s]}</span>;
}

// One malformed record breaks only the part that shows it. It is tried again when the records change, but not on the 2-second `sys` frames, which only replace
// mac/guard/heat and would make it throw all the time.
const recordsOf = (s) => (s && typeof s === 'object'
  ? Object.keys(s).filter((k) => k !== 'mac' && k !== 'guard' && k !== 'heat' && k !== 'sys_ts').map((k) => s[k]) : [s]);
const sameRecords = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);

export class Boundary extends Component {
  static contextType = Ctx;
  constructor(props) {
    super(props);
    this.state = { error: null };
    this.failedOn = null;
  }
  static getDerivedStateFromError(error) { return { error }; }
  componentDidCatch(error) {
    console.error('Part of the page could not be shown:', error);
  }
  componentDidUpdate() {
    if (this.state.error && this.failedOn && !sameRecords(this.failedOn, recordsOf(this.context && this.context.state))) {
      this.failedOn = null;
      this.setState({ error: null });
    }
  }
  render() {
    if (!this.state.error) return this.props.children;
    // remember the records this failed on (render runs right after the error, with the same context)
    if (!this.failedOn) this.failedOn = recordsOf(this.context && this.context.state);
    const label = typeof this.props.label === 'string' && this.props.label ? `"${this.props.label}"` : 'This part';
    return (
      <div className={`card card-broken ${this.props.inline ? 'is-inline' : ''}`} role="alert">
        <p className="small muted">{label} couldn't be shown because some of its data is malformed. The rest of the page is unaffected.</p>
      </div>
    );
  }
}

export function Card(props) {
  return (
    <Boundary label={typeof props.title === 'string' ? props.title : ''}>
      <CardInner {...props} />
    </Boundary>
  );
}

function CardInner({ title, sub, right, children, className = '', source, id, label }) {
  return (
    <section className={`card ${source ? `card-src-${srcOf(source)}` : ''} ${className}`} id={id} aria-label={label}>
      {(title || right) && (
        <header className="card-head">
          <div className="card-titles">
            {/* no eyebrows: one heading style everywhere (15 px semibold title + muted subtitle); a section's jump-bar
                name is part of its title ("Checks: are the numbers normal?") */}
            {title && <h2>{title}</h2>}
            {sub && <p className="card-sub">{sub}</p>}
          </div>
          {right && <div className="card-right">{right}</div>}
        </header>
      )}
      {children}
    </section>
  );
}

export function TableWrap({ children }) {
  return <div className="table-wrap">{children}</div>;
}

// `limit` (0-1): drawn as a tick; only the part of the bar above it is red.
export function Meter({ label, value, frac, tone = 'neutral', note, limit = null, limitLabel = null, limitNote = null, full = false, waiting = 0, held = false }) {
  const f = frac == null || !isFinite(frac) ? null : Math.max(0, Math.min(1, frac));
  const lim = limit == null || !isFinite(limit) ? null : Math.max(0, Math.min(1, limit));
  const over = f != null && lim != null && f > lim;
  return (
    <div className={`meter ${full ? 'is-full' : ''} ${over ? 'is-over' : ''} ${held ? 'is-held' : ''}`}>
      <div className="meter-top">
        <span className="meter-label">{label}</span>
        <span className="meter-value">{value}{full && <span className="meter-full"> · full</span>}{waiting > 0 && <span className="meter-wait"> · {waiting} waiting</span>}</span>
      </div>
      <div className="meter-bar" aria-hidden="true">
        {/* a resource that is held but idle is a striped, muted fill at 100% ("held · idle"), not an empty bar */}
        {held && <div className="meter-fill is-held" style={{ width: '100%' }} />}
        {!held && f != null && !over && <div className={`meter-fill tone-${tone}`} style={{ width: `${f * 100}%` }} />}
        {over && <>
          <div className="meter-fill tone-neutral" style={{ width: `${lim * 100}%` }} />
          <div className="meter-over tone-bad" style={{ left: `${lim * 100}%`, width: `${(f - lim) * 100}%` }} />
        </>}
        {lim != null && <i className="meter-limit" style={{ left: `${lim * 100}%` }} />}
      </div>
      {/* the limit tick says what it is, right under it on the bar ("limit 64 MB", "limit 3,500 RPM") */}
      {lim != null && limitLabel && (
        <div className="meter-scale">
          <span className={`meter-limit-label ${lim > 0.85 ? 'at-end' : lim < 0.15 ? 'at-start' : ''}`} style={{ left: `${lim * 100}%` }}>{limitLabel}{limitNote ? <span className="meter-over-t"> · {limitNote}</span> : null}</span>
        </div>
      )}
      {note && <div className="meter-note">{note}</div>}
    </div>
  );
}

// tone: '' (cyan, live work) | 'bad' (muted red: a failed job) | 'neutral' (grey: cancelled)
export function Progress({ value, tone = '' }) {
  if (value == null || !isFinite(value)) return <span className="muted progress-none">–</span>;
  const f = Math.max(0, Math.min(1, value));
  const p = progressPct(f);
  return (
    <div className={`progress ${tone ? `progress-${tone}` : ''}`} title={`${p}%`}>
      <div className="progress-bar"><div className="progress-fill" style={{ width: `${f * 100}%` }} /></div>
      <span className="progress-num">{p}%</span>
    </div>
  );
}

// one shared rule for display text: hyphenated and range tokens ("CIFAR-100", "1–5", "re-run") never break
// at the hyphen/dash on a phone. Only those tokens are wrapped in a nowrap span; other words wrap normally.
// (A word longer than LONG is one too: it breaks after its separators.)
const JOINED = /(\S+[-\u2013]\S+|\S{25,})/;
// shorten text for a 2-line slot: cut at a word boundary (never inside a number or range), drop trailing
// punctuation, then "…". Text that fits comes back unchanged.
export function cutWords(t, max) {
  const s = String(t ?? '').replace(/\s+/g, ' ').trim();
  if (s.length <= max) return s;
  let cut = s.slice(0, max + 1);
  const sp = cut.lastIndexOf(' ');
  cut = sp > max * 0.5 ? cut.slice(0, sp) : s.slice(0, max);
  cut = cut.replace(/[\s.,;:!?·\-\u2013\u2014(\[]+$/u, '');
  // and no dangling little word before the "…" ("Needs relaunch: A…", "went to…")
  for (let k = 0; k < 3 && /\s(a|an|the|to|of|by|for|and|in|on|at|with)$/i.test(cut); k++) cut = cut.replace(/\s\S+$/, '').replace(/[\s.,;:!?·\-\u2013\u2014(\[]+$/u, '');
  return `${cut}…`;
}
// a line clamped by CSS (e.g. 2 lines) whose text is shortened word by word until it fits, so a cut never lands
// inside a word or number; numbers stay with their unit. The full text goes in title.
export function FitText({ text, className, max = 120, as: Tag = 'div' }) {
  const ref = useRef(null);
  const full = String(text ?? '');
  const glue = (t) => t.replace(/(\d) (?=(h|min|s|GB|ago)\b)/g, '$1\u00a0');
  const fit = () => {
    const el = ref.current; if (!el) return;
    let n = Math.min(max, full.length);
    el.textContent = glue(cutWords(full, n));
    while (el.scrollHeight > el.clientHeight + 1 && n > 8) {
      const cur = cutWords(full, n); const sp = cur.replace(/…$/, '').lastIndexOf(' ');
      n = sp > 0 ? sp : n - 4;
      el.textContent = glue(cutWords(full, n));
    }
  };
  useLayoutEffect(() => { fit(); window.addEventListener('resize', fit); return () => window.removeEventListener('resize', fit); });
  return <Tag ref={ref} className={className} title={full} />;   // text is set (and re-fitted) in the layout effect
}
export function Keep({ children }) {
  if (typeof children !== 'string') return children ?? null;
  const parts = children.split(JOINED);
  if (parts.length === 1) return children;
  return <>{parts.map((x, i) => (i % 2 ? (x.length > LONG ? <LongWord key={i}>{x}</LongWord> : <span key={i} className="nw">{x}</span>) : x))}</>;
}

// A path, a test's name or another long word: it may break after its separators ("payments::", "checkout/"), and elsewhere only where not even
// the piece between two of them fits. A break leaves nothing in the text, so it can still be copied.
const LONG = 24;
const pieces = (word) => word.match(/[^/\\_.,:=@-]*[/\\_.,:=@-]+|[^/\\_.,:=@-]+/g);
function LongWord({ children }) {
  return <span className="long-word">{pieces(children).map((x, i) => <Fragment key={i}>{i > 0 && <wbr />}{x}</Fragment>)}</span>;
}

// Text whose words never break inside (no "(ViT-" / "B)" splits at a hyphen): lines wrap only at spaces, and inside long words (LongWord).
export function Words({ children }) {
  const t = typeof children === 'string' ? children : typeof children === 'number' ? String(children) : null;
  if (t == null) return children ?? null;
  const w = t.split(/(\s+)/);
  return <>{w.map((x, i) => (/^\s+$/.test(x) ? x : x.length > LONG ? <LongWord key={i}>{x}</LongWord> : x ? <span key={i} className="nw">{x}</span> : null))}</>;
}

// "a · b · c", without a dot at the start or end of a wrapped line: each item has its separator in front, and the box is pulled left by that width and clipped
// there. The dots stay in the text for screen readers.
export function Seps({ children, sep = '·' }) {
  const items = Children.toArray(children).filter((x) => x != null && x !== false && x !== '');
  return <span className="seps-in">{items.map((x, i) => (
    <span key={i} className={`sep-i ${i ? '' : 'sep-0'}`}>{i ? <wbr /> : null}<span className="nw">{i ? <span className="sep">{` ${sep} `}</span> : null}{x}</span></span>
  ))}</span>;
}

// The Tab key stays inside a panel that lies over the page
export function keepTabIn(e, el) {
  const f = el ? [...el.querySelectorAll('button, a[href], select, input, textarea, [tabindex]:not([tabindex="-1"])')].filter((x) => !x.disabled) : [];
  if (!f.length) return;
  if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
  else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
}

// An open menu closes on a click outside of refs, on Escape and when the window changes its size. close(byKey), or false while it is shut.
export function useDismiss(refs, close, touch = false) {
  useEffect(() => {
    if (!close) return undefined;
    const onDown = (e) => { if (!refs.some((r) => r.current && r.current.contains(e.target))) close(false); };
    const onKey = (e) => { if (e.key === 'Escape') { e.preventDefault(); close(true); } };
    const onResize = () => close(false);
    document.addEventListener('mousedown', onDown);
    if (touch) document.addEventListener('touchstart', onDown, { passive: true });
    document.addEventListener('keydown', onKey);
    window.addEventListener('resize', onResize);
    return () => { document.removeEventListener('mousedown', onDown); document.removeEventListener('touchstart', onDown); document.removeEventListener('keydown', onKey); window.removeEventListener('resize', onResize); };
  });
}

// Where a row that scrolls sideways goes on: -> [the classes that fade those ends, look again]
export function useFades(ref) {
  const [edge, setEdge] = useState({ l: false, r: false });
  const check = useCallback(() => {
    const el = ref.current;
    if (el) setEdge({ l: el.scrollLeft > 2, r: el.scrollLeft + el.clientWidth < el.scrollWidth - 2 });
  }, [ref]);
  return [`${edge.l ? 'fade-l' : ''} ${edge.r ? 'fade-r' : ''}`, check];
}

// A row that snaps to the start of its items can also rest at its far end, with an item cut at the left. A trailing spacer (the list's ::after, --snap-end wide)
// puts an item's start there.
export function snapEnd(el, pad = 16) {
  if (!el) return;
  el.style.setProperty('--snap-end', '0px');
  const max0 = el.scrollWidth - el.clientWidth;
  if (max0 <= 0) return;
  const base = el.getBoundingClientRect().left - el.scrollLeft;
  const pts = [...el.children].map((c) => c.getBoundingClientRect().left - base - pad).filter((s) => s >= max0 - 0.5);
  if (!pts.length) return;
  const add = Math.min(...pts) - max0;
  if (add > 0.5) el.style.setProperty('--snap-end', `${Math.ceil(add)}px`);
}

// Left / Right / Home / End in a row of chips. They only move the focus; the row scrolls, never the page. Space opens a link chip as Enter does.
export function chipKeys(e) {
  const list = e.currentTarget;
  const items = [...list.querySelectorAll('[data-chip]')];
  const i = items.indexOf(document.activeElement);
  if (i < 0) return;
  if (e.key === ' ' && items[i].tagName === 'A') { e.preventDefault(); items[i].click(); return; }
  if (!['ArrowRight', 'ArrowLeft', 'Home', 'End'].includes(e.key) || e.altKey || e.ctrlKey || e.metaKey) return;
  e.preventDefault();
  const n = e.key === 'Home' ? 0 : e.key === 'End' ? items.length - 1 : (i + (e.key === 'ArrowRight' ? 1 : -1) + items.length) % items.length;
  const el = items[n];
  el.focus({ preventScroll: true });
  const r = el.getBoundingClientRect(), s = list.getBoundingClientRect(), pad = 16;
  if (r.left < s.left + pad) list.scrollLeft -= s.left + pad - r.left;
  else if (r.right > s.right - pad) list.scrollLeft += r.right - (s.right - pad);
}

// A card that starts collapsed: header row with title + count + Show/Hide. The body is rendered only when
// open (not just hidden), so collapsed content is out of the page text, the tab order and the a11y tree.
export function CollapsibleCard({ title, sub, what, children, id, defaultOpen = false, className = '' }) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <Card id={id} className={`collapsible ${open ? 'is-open' : 'is-closed'} ${className}`} title={title} sub={sub}
      right={(
        <button type="button" className="btn btn-quiet btn-disclose" aria-expanded={open} aria-label={`${open ? 'Hide' : 'Show'} ${what}`}
          onClick={() => setOpen((v) => !v)}>
          {open ? 'Hide' : 'Show'}<span className="chev" aria-hidden="true" />
        </button>
      )}>
      {open ? children : null}
    </Card>
  );
}

export function Empty({ children }) {
  return <p className="empty">{children}</p>;
}

// Text on at most `lines` lines, with a "more" button when that hides some of it.
export function MoreText({ as: Tag = 'p', className = '', lines = 2, children, what = 'text' }) {
  const ref = useRef(null);
  const [open, setOpen] = useState(false);
  const [over, setOver] = useState(false);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || open) return undefined;
    const check = () => setOver(el.scrollHeight > el.clientHeight + 1);
    check();
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(check) : null;
    if (ro) ro.observe(el);
    return () => { if (ro) ro.disconnect(); };
  });
  return (
    <div className={`more-text ${className} ${open ? 'is-open' : 'is-clamped'}`}>
      <Tag ref={ref} className="more-body" style={open ? undefined : { WebkitLineClamp: lines }}>{children}</Tag>
      {(over || open) && (
        // an inline text toggle "more" / "less" (no pill, no border; on a phone a 44 px invisible hit area)
        <button type="button" className="more-btn" aria-expanded={open} title={open ? `Show less of the ${what}` : `Show the full ${what}`}
          onClick={(e) => { e.stopPropagation(); setOpen((v) => !v); }}>{open ? 'less' : 'more'}</button>
      )}
    </div>
  );
}

// The same, cut only between words: words are dropped from the end until "… more" fits on the last line. Hyphenated names ("CIFAR-100") never break (Keep).
export function ClampWords({ text, lines = 4, className = '', what = 'text' }) {
  const full = String(text ?? '').replace(/\s+/g, ' ').trim();
  const ref = useRef(null);
  const [open, setOpen] = useState(false);
  const [cut, setCut] = useState(null);         // null = fits in full; a number = how many words are shown
  const words = full ? full.split(' ') : [];
  // measured in a hidden twin of the same width (React renders it empty, so its text can be set here)
  const fit = () => {
    const el = ref.current;
    if (!el || open) return;
    const m = el.querySelector('.cw-measure');
    if (!m) return;
    const lh = parseFloat(getComputedStyle(el).lineHeight) || 20;
    const max = lh * lines + 2;
    m.textContent = full.replace(/-/g, '‑');
    if (m.getBoundingClientRect().height <= max) { if (cut !== null) setCut(null); return; }
    let n = words.length;
    while (n > 1) {
      n -= 1;
      m.textContent = `${words.slice(0, n).join(' ').replace(/[\s,.;:–-]+$/, '').replace(/-/g, '‑')}… more`;
      if (m.getBoundingClientRect().height <= max) break;
    }
    if (cut !== n) setCut(n);
  };
  useLayoutEffect(() => {
    fit();
    const ro = typeof ResizeObserver !== 'undefined' && ref.current ? new ResizeObserver(() => fit()) : null;
    if (ro) ro.observe(ref.current.parentElement || ref.current);
    return () => { if (ro) ro.disconnect(); };
  });
  const shown = open || cut == null ? full : `${words.slice(0, cut).join(' ').replace(/[\s,.;:–-]+$/, '')}`;
  return (
    <div ref={ref} className={`clampw ${className} ${open ? 'is-open' : cut != null ? 'is-cut' : ''}`} title={cut != null && !open ? full : undefined}>
      <span className="cw-body"><Keep>{shown}</Keep>{!open && cut != null ? '…' : ''}</span>
      {(open || cut != null) && (
        <>{' '}<button type="button" className="more-btn cw-more" aria-expanded={open} title={open ? `Show less of the ${what}` : `Show the full ${what}`}
          onClick={(e) => { e.stopPropagation(); setOpen((v) => !v); }}>{open ? 'less' : 'more'}</button></>
      )}
      <span className="cw-measure" aria-hidden="true" />
    </div>
  );
}

// The help of one control (the (i) next to Resume all), under the header and never past the edge of the window.
export function HelpPopover({ btn, onClose, id, label, children }) {
  const pop = useRef(null);
  const [pos, setPos] = useState(null);
  useLayoutEffect(() => {
    const b = btn && btn.current;
    if (!b) return;
    const r = b.getBoundingClientRect();
    const head = document.querySelector('header.top');
    const top = Math.max(r.bottom, head ? head.getBoundingClientRect().bottom : 0) + 6;
    const w = Math.min(320, window.innerWidth - 16);
    setPos({ top, left: Math.max(8, Math.min(window.innerWidth - w - 8, r.right - w)), w });
  }, [btn]);
  useEffect(() => { if (pos && pop.current) pop.current.focus({ preventScroll: true }); }, [pos]);
  useDismiss([btn, pop], onClose, true);
  return createPortal(
    <div className="pub-pop help-pop" id={id} role="dialog" aria-label={label} tabIndex={-1} ref={pop}
      style={pos ? { top: pos.top, left: pos.left, width: pos.w } : { visibility: 'hidden' }}>
      {children}
    </div>,
    document.body,
  );
}

// Appearance, a segmented control: Match system / Light / Dark (a viewer preference, stored in this browser only).
// Arrow keys move the choice, as in any radio group.
export function ThemeControl({ label = 'Appearance', compact = false, id }) {
  const { pref, theme, setPref } = useTheme();
  const onKey = (e) => {
    const i = THEME_CHOICES.findIndex(([k]) => k === pref);
    const d = e.key === 'ArrowRight' || e.key === 'ArrowDown' ? 1 : e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? -1 : 0;
    if (!d) return;
    e.preventDefault();
    const n = THEME_CHOICES[(i + d + THEME_CHOICES.length) % THEME_CHOICES.length][0];
    setPref(n);
    requestAnimationFrame(() => { const b = e.currentTarget && e.currentTarget.querySelector(`[data-v="${n}"]`); if (b) b.focus(); });
  };
  return (
    <div className={`theme-seg ${compact ? 'is-compact' : ''}`} role="radiogroup" aria-label={label} id={id} onKeyDown={onKey}
      title={pref === 'system' ? `Following your system setting (now ${theme})` : undefined}>
      {THEME_CHOICES.map(([k, name]) => (
        <button key={k} type="button" role="radio" data-v={k} aria-checked={pref === k} tabIndex={pref === k ? 0 : -1}
          className={`theme-opt ${pref === k ? 'is-on' : ''}`} onClick={() => setPref(k)}>
          {name}
        </button>
      ))}
    </div>
  );
}
