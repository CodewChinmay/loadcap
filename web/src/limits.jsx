// The owner's limits: the card in Now, their part of the settings, and asked / used of a job. Local only: controls.jsx
// imports this, so the public build leaves it out. What the numbers mean is in limits.js.
import { Fragment, useState } from 'react';
import { arr, isNum, obj, ramLimit, ramOf, upper } from './format.js';
import { Card, Pill, Seps, useApp } from './ui.jsx';
import { goTo, viewHref } from './nav.js';
import { amount, CAPS, capsNow, capsWords, canLimitRam, changeWords, diskFree, jobNotes, keepIsDefault, leaseLabel, limitRows, LIVE, liveWords, lockWords, overUse, SITUATIONS, sizeWords, undoPatch, useWords, WHAT,
  whenWords, wouldRefuse, FIRST_KIND } from './limits.js';

// ---------------------------------------------------------------- the card
const show = (r, v) => (r.key === 'max_ram_gb' ? ramLimit(v) : r.gb ? `${v} GB` : r.pct ? `${v}%` : r.rpm ? `${Math.round(v).toLocaleString('en-US')} RPM` : String(v));

function RuleState({ r }) {
  return <Pill tone={r.in_force ? 'info' : 'neutral'}>{r.in_force ? 'In force' : r.in_force === false ? 'Not now' : 'Skipped'}</Pill>;
}

export function LimitsTable({ onChange, btnRef }) {
  const { state } = useApp();
  if (!state.limits || !state.mac) return null;                 // an older coordinator
  const rows = limitRows(state), rules = [...arr(obj(state.limits).rules)].sort((a, b) => (b.in_force === true) - (a.in_force === true));
  const none = <span aria-label="none">–</span>;
  return (
    <Card id="sec-limits" className="lim-card flat-phone" title="Limits" sub="What all jobs together may ask for. When it is full, new jobs wait."
      right={<button type="button" className="btn btn-quiet lim-change" ref={btnRef} onClick={onChange}>Change limits</button>}>
      {/* roles are spelled out: on a phone the rows are grids, and some browsers then forget that this is a table */}
      <table className="lim-table" role="table" aria-label="Limits in force now">
        <thead role="rowgroup"><tr role="row">{['Limit on', 'Asked for', 'Used', 'Limit', 'Where the limit comes from'].map((h) => <th key={h} role="columnheader" scope="col">{h}</th>)}</tr></thead>
        <tbody role="rowgroup">
          {rows.map((r) => (
            <tr key={r.key} role="row">
              <th role="rowheader" scope="row">{r.what}</th>
              <td role="cell" data-label="Asked for" className={r.asked == null ? 'is-none' : ''}>{r.asked == null ? none : <>{show(r, r.asked)}{r.full && <span className="lim-full"> · full</span>}</>}</td>
              <td role="cell" data-label={r.usedWords ? 'Now' : 'Used'} className={r.used == null && !r.usedWords ? 'is-none' : ''}>{r.usedWords || (r.used == null ? none : show(r, r.used))}</td>
              <td role="cell" data-label="Limit" className="lim-limit"><b>{isNum(r.limit) ? show(r, r.limit) : 'no limit'}</b></td>
              <td role="cell" className={`lim-source ${r.rule ? 'is-rule' : ''}`}>{r.source}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {liveWords(state).map((w) => <p key={w} className="lim-locked">{w}</p>)}
      {lockWords(state) && <p className="lim-locked">{lockWords(state)}</p>}
      {rules.length > 0 && (
        <div className="lim-rules">
          <h3>Rules by situation</h3>
          <ul>{rules.map((r) => <li key={r.when}><RuleState r={r} /><span><b>{upper(whenWords(r.when))}</b>: {capsWords(r.caps)} <span className="muted">({r.why})</span></span></li>)}</ul>
        </div>
      )}
    </Card>
  );
}

// The same in one line above the running jobs: how much of the totals is asked for, and the way to the card
export function LimitsLine() {
  const { state } = useApp();
  if (!state.mac) return null;
  // (how many jobs: beside the computer's name already)
  const full = limitRows(state).filter((r) => CAPS.includes(r.key) && r.key !== 'max_mac_jobs' && isNum(r.limit));
  return (
    <p className="lim-line"><span className="seps"><Seps>
      {full.map((r) => <Fragment key={r.key}>{r.gb ? `${ramOf(r.asked, r.limit)} asked for` : `${r.asked} of ${r.limit} CPU cores asked for`}{r.full && <b> (full)</b>}</Fragment>)}
      <a href={viewHref('now')} onClick={(e) => { e.preventDefault(); goTo('now', 'sec-limits'); }}>Limits<span aria-hidden="true"> ↓</span></a>
    </Seps></span></p>
  );
}

// ---------------------------------------------------------------- settings
// One limit: a number and a clear "Off" (`off`: its label). An empty field means off; leaving it empty changes nothing, so
// that a limit never goes away by accident.
let seq = 0;
// (a button that goes away or is disabled by its own click would drop the keyboard's place)
const focusOn = (id) => { const el = document.getElementById(id); if (el) el.focus({ preventScroll: true }); };
function LimitField({ label, unit, value, set, int = false, zero = false, below = null, least = null, help, off = 'Off', offValue = 0, onSave }) {
  const saved = set ? String(value) : '';
  const [typed, setTyped] = useState(null);           // null: what is saved
  const [err, setErr] = useState('');
  const [id] = useState(() => `lim-${++seq}`);
  const commit = () => {
    if (typed === null) return;
    const n = Number(typed);
    if (typed.trim() === '' || typed === saved) { setTyped(null); setErr(''); return; }
    if (!isFinite(n) || (int && !Number.isInteger(n)) || (zero ? n < 0 : n <= 0) || (below != null && n >= below) || (least != null && n < least)) {
      setErr(least != null ? `Use a whole number from ${least} to ${below - 1}.` : `Use ${int ? 'a whole number' : 'a number'} ${zero ? 'of 0 or more' : 'above 0'}${below != null ? ` and below ${below}` : ''}.`);
      return;
    }
    setErr('');
    onSave(n).then(() => setTyped(null));
  };
  return (
    <div className="field lim-field">
      <label className="field-label" htmlFor={id}>{label}{unit && <span className="lim-unit"> ({unit})</span>}</label>
      <div className="lim-input">
        <input id={id} type="number" inputMode={int ? 'numeric' : 'decimal'} min={least ?? (zero ? 0 : int ? 1 : 0.5)} step={int ? 1 : 0.5} value={typed ?? saved} placeholder={off.toLowerCase()}
          aria-invalid={!!err} aria-describedby={`${id}-h`} onChange={(e) => { setTyped(e.target.value); setErr(''); }} onBlur={commit}
          onKeyDown={(e) => { if (e.key === 'Enter') commit(); }} />
        <button type="button" className="btn btn-quiet lim-off" aria-label={`${label}: ${off.toLowerCase()}`} disabled={!set}
          onMouseDown={(e) => e.preventDefault()} onClick={() => { setTyped(null); setErr(''); focusOn(id); onSave(offValue); }}>{off}</button>
      </div>
      <span className={`field-help ${err ? 'text-bad' : ''}`} id={`${id}-h`} role={err ? 'alert' : undefined}>{err || help}</span>
    </div>
  );
}

const KINDS = <><option value="jobs_cap_pct">loadcap’s jobs only</option><option value="cpu_cap_pct">the whole computer</option></>;
// What the live CPU target counts: loadcap's own jobs, or everything that runs. There is one target, so setting one kind
// clears the other: liveTarget(n, kind) is what is sent.
export function LiveKind({ value, onChange, label = 'The target counts' }) {
  return (
    <label className="field lim-kind"><span className="field-label">{label}</span>
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        {KINDS}
      </select>
    </label>
  );
}
export const liveTarget = (n, kind) => ({ ...Object.fromEntries(LIVE.map((k) => [k, 0])), [kind]: n });
const KEEP = 'CPU cores kept free';                  // the CPU limit said the other way round: the cores of the machine less these

const RULE_FIELDS = [['max_cpu_cores', '', true], ['max_ram_gb', 'GB', false], ['max_mac_jobs', '', true]];

function Rule({ name, r, change, cores }) {
  const caps = obj(r.caps), live = LIVE.find((k) => caps[k]), [kind, setKind] = useState(FIRST_KIND), counts = live || kind;
  return (
    <fieldset className="lim-rule">
      <legend>{upper(whenWords(name))}</legend>
      <div className="lim-rule-top"><RuleState r={r} /><span className="field-help">{r.why}</span>
        <button type="button" className="btn btn-quiet" aria-label={`Remove the rule ${whenWords(name)}`} onClick={async () => { if (await change(null, name)) focusOn('set-rules-h'); }}>Remove</button></div>
      {RULE_FIELDS.map(([k, unit, int]) => (
        <LimitField key={k} label={WHAT[k]} unit={unit} int={int} value={caps[k]} set={!!caps[k]} onSave={(v) => change({ [k]: v }, name)} />
      ))}
      {cores > 1 && <LimitField label={KEEP} int below={cores} value={cores - caps.max_cpu_cores} set={caps.max_cpu_cores > 0 && caps.max_cpu_cores < cores}
        help={`The CPU limit the other way round: this machine has ${cores}.`} onSave={(v) => change({ max_cpu_cores: v && cores - v }, name)} />}
      <LimitField label="Live CPU target" unit="%" int least={10} below={96} value={caps[live]} set={!!live}
        help="Slows the jobs that run already, too." onSave={(v) => change(liveTarget(v, counts), name)} />
      <LiveKind value={counts} onChange={(k) => { setKind(k); if (live) change(liveTarget(caps[live], k), name); }} />
    </fieldset>
  );
}

function NewRule({ have, change, cores }) {
  const free = Object.keys(SITUATIONS).filter((k) => !have.includes(k));
  const [pick, setPick] = useState('');
  const [from, setFrom] = useState('22:00');
  const [to, setTo] = useState('07:00');
  const [caps, setCaps] = useState({});               // as typed; keep: cores kept free, live: the target in percent
  const [counts, setCounts] = useState(FIRST_KIND);
  const type = (k, v) => { setCaps({ ...caps, [k]: v }); setErr(''); };
  const [err, setErr] = useState('');
  const kind = pick === 'hours' || free.includes(pick) ? pick : free[0] || 'hours';
  const add = async (e) => {
    e.preventDefault();
    const name = kind === 'hours' ? `${from}-${to}` : kind, patch = {};
    for (const [k, , int] of RULE_FIELDS) {
      const t = (caps[k] ?? '').trim(), n = Number(t);
      if (t === '') continue;
      if (!isFinite(n) || n <= 0 || (int && !Number.isInteger(n))) { setErr(`${WHAT[k]}: use ${int ? 'a whole number' : 'a number'} above 0.`); return; }
      patch[k] = n;
    }
    const keep = Number(caps.keep || 0), live = Number(caps.live || 0);
    if (keep) {
      if (patch.max_cpu_cores) { setErr(`Give ${WHAT.max_cpu_cores} or ${KEEP}, not both.`); return; }
      if (!Number.isInteger(keep) || keep < 1 || keep >= cores) { setErr(`${KEEP}: use a whole number from 1 to ${cores - 1}.`); return; }
      patch.max_cpu_cores = cores - keep;
    }
    if (live) {
      if (!Number.isInteger(live) || live < 10 || live > 95) { setErr('Live CPU target: use a whole number from 10 to 95.'); return; }
      patch[counts] = live;
    }
    if (kind === 'hours' && (!from || !to || from === to)) { setErr('Give two different times.'); return; }
    if (have.includes(name)) { setErr('There is a rule for these hours already. Change that one.'); return; }
    if (!Object.keys(patch).length) { setErr('Say at least one limit.'); return; }
    setErr('');
    if (await change(patch, name)) setCaps({});
  };
  return (
    <form className="lim-rule lim-new" onSubmit={add} aria-label="Add a rule" noValidate>
      <label className="field"><span className="field-label">Add a rule</span>
        <select value={kind} onChange={(e) => { setPick(e.target.value); setErr(''); }}>
          {free.map((k) => <option key={k} value={k}>{upper(SITUATIONS[k])}</option>)}
          <option value="hours">From … to …</option>
        </select>
      </label>
      {kind === 'hours' && (
        <div className="lim-hours">
          <label><span>From</span><input type="time" value={from} onChange={(e) => setFrom(e.target.value)} /></label>
          <label><span>To</span><input type="time" value={to} onChange={(e) => setTo(e.target.value)} /></label>
        </div>
      )}
      <div className="lim-three">
        {RULE_FIELDS.map(([k, unit, int]) => (
          <label key={k}><span>{WHAT[k]}{unit && ` (${unit})`}</span>
            <input type="number" inputMode={int ? 'numeric' : 'decimal'} min={int ? 1 : 0.5} step={int ? 1 : 0.5} placeholder="no limit" value={caps[k] ?? ''}
              onChange={(e) => type(k, e.target.value)} /></label>
        ))}
        {cores > 1 && <label><span>{KEEP}</span>
          <input type="number" inputMode="numeric" min={1} max={cores - 1} step={1} placeholder="no limit" value={caps.keep ?? ''} onChange={(e) => type('keep', e.target.value)} /></label>}
        <label><span>Live CPU target (%)</span>
          <input type="number" inputMode="numeric" min={10} max={95} step={5} placeholder="no target" value={caps.live ?? ''} onChange={(e) => type('live', e.target.value)} /></label>
        {caps.live && <label><span>The target counts</span>
          <select value={counts} onChange={(e) => setCounts(e.target.value)}>{KINDS}</select></label>}
      </div>
      {err && <p className="field-help text-bad" role="alert">{err}</p>}
      <button type="submit" className="btn">Add rule</button>
    </form>
  );
}

// call: the API of ControlsRoot. children: fields that belong to the queue totals and save by themselves (GPU jobs). live: the
// section of the live CPU target, which rules by situation can set too
export function LimitsSettings({ call, live, children }) {
  const { state } = useApp();
  const [done, setDone] = useState(null);             // the last change: {words, undo}
  const s = obj(state.settings), m = obj(state.mac), lim = state.limits, now = capsNow(state);
  const send = async (body, patch, rule) => {
    const before = await call('GET', '/state');       // read just before and after: what the page shows can be a moment old
    if (!before || before.mock) { if (before) await call('PUT', '/settings', body); return !!before; }
    if (!(await call('PUT', '/settings', body))) return false;
    const after = await call('GET', '/state');
    if (after) setDone({ words: changeWords(before, after, patch, rule), undo: { body: undoPatch(before, patch, rule), patch, rule } });
    return true;
  };
  // rule: the situation the limit is for, or null for the totals that always count. patch null: remove that rule
  const change = async (patch, rule = null) => {
    if (!rule) {
      const lost = wouldRefuse(state, patch);
      if (lost.length && !window.confirm(`${lost.map((l) => leaseLabel(state, l)).join(', ')} ${lost.length === 1 ? 'waits and asks' : 'wait and ask'} for more than that. With this limit ${lost.length === 1 ? 'it is' : 'they are'} refused and must be started again. Set it anyway?`)) return false;
      if (patch.ram_headroom_gb > m.ram_available_gb && limitRows(state)[2].asked && !window.confirm(`Only ${m.ram_available_gb.toFixed(1)} GB is free now, less than you want to keep free: the memory guard may stop running jobs. Set it anyway?`)) return false;
    }
    return send(rule ? { limit_rules: { [rule]: patch } } : patch, patch || {}, rule);
  };
  const by = obj(obj(lim).by);
  const help = (k, words) => (by[k] ? `${words} Now ${amount(k, now[k])}: your rule ${whenWords(by[k])}.` : words);
  const rules = arr(obj(lim).rules);
  return (
    <>
      <section className="set-sec" id="set-limits" aria-labelledby="set-limits-h">
        <h3 className="set-head" id="set-limits-h" tabIndex={-1}>Queue totals</h3>
        <p className="field-help">What all jobs together may ask for, at all times. A lower number never stops a running job: new ones wait. A job that alone asks for more is refused.</p>
        {lockWords(state) && <p className="lim-locked">{lockWords(state)}</p>}
        <LimitField label={WHAT.max_cpu_cores} int value={s.max_cpu_cores} set={s.max_cpu_cores > 0} help={help('max_cpu_cores', isNum(m.cores) ? `This machine has ${m.cores}.` : '')} onSave={(v) => change({ max_cpu_cores: v })} />
        {m.cores > 1 && <LimitField label={KEEP} int below={m.cores} value={m.cores - s.max_cpu_cores} set={s.max_cpu_cores > 0 && s.max_cpu_cores < m.cores}
          help="For you: the CPU limit said the other way round." onSave={(v) => change({ max_cpu_cores: v && m.cores - v })} />}
        <LimitField label={WHAT.max_ram_gb} unit="GB" value={s.max_ram_gb} set={s.max_ram_gb > 0} help={help('max_ram_gb', isNum(m.ram_total_gb) ? `This machine has ${Math.round(m.ram_total_gb)} GB.` : '')} onSave={(v) => change({ max_ram_gb: v })} />
        <LimitField label={WHAT.max_mac_jobs} int value={s.max_mac_jobs} set={s.max_mac_jobs > 0} help={help('max_mac_jobs', 'A paused job that keeps its slot counts too.')} onSave={(v) => change({ max_mac_jobs: v })} />
        <LimitField label={WHAT.ram_headroom_gb} unit="GB" zero below={m.ram_total_gb ?? null} value={s.ram_headroom_gb} set={isNum(s.ram_headroom_gb) && !(lim && keepIsDefault(state))} off="Auto" offValue={null}
          help={`For everything else on this machine. The memory guard uses it too and can stop running jobs for it.${lim ? ` Auto: ${amount('ram_headroom_gb', lim.default_headroom_gb)}.` : ''}`} onSave={(v) => change({ ram_headroom_gb: v })} />
        {isNum(s.keep_disk_gb) && <LimitField label={WHAT.keep_disk_gb} unit="GB" value={s.keep_disk_gb} set={s.keep_disk_gb > 0} help={`New jobs wait while less than this is free.${diskFree(state) ? ` Now: ${diskFree(state)}.` : ''}`} onSave={(v) => change({ keep_disk_gb: v })} />}
        {children}
      </section>
      {live}
      {lim && (
        <section className="set-sec" aria-labelledby="set-rules-h">
          <h3 className="set-head" id="set-rules-h" tabIndex={-1}>Rules by situation</h3>
          <p className="field-help">Lower limits while something is so. The smallest limit in force counts. A rule never stops or refuses a job: new ones wait until it is over. A live CPU target also slows the jobs that run already.</p>
          {rules.map((r) => <Rule key={r.when} name={r.when} r={r} change={change} cores={m.cores} />)}
          <NewRule have={rules.map((r) => r.when)} change={change} cores={m.cores} />
        </section>
      )}
      {/* stays in view at the bottom of the settings, whatever part was changed; always there, so that screen readers hear it */}
      <div className="lim-done" role="status">
        {done && <>
          <div>{done.words.map((w) => <p key={w}>{w}</p>)}</div>
          {!lockWords(state) && <button type="button" className="btn" onClick={() => send(done.undo.body, done.undo.patch, done.undo.rule)}>Undo</button>}
          <button type="button" className="btn btn-quiet" onClick={() => { setDone(null); focusOn('set-limits-h'); }}>OK</button>
        </>}
      </div>
    </>
  );
}

// ---------------------------------------------------------------- one job
// The fields of "Limit this job": what `loadcap limits --job` can change while it runs. Empty: no limit. Only what was changed is sent.
export function LimitJob({ job, call, toast, onDone }) {
  const { state } = useApp();
  const w = useWords(job), ram = canLimitRam(state, job), first = ram && obj(job.use).over_ram_gb > 0 ? 'max_ram' : 'max_cpu';
  const had = { max_cpu: job.max_cpu ? String(job.max_cpu) : '', max_ram: job.max_ram ? String(job.max_ram) : '' };
  const [typed, setTyped] = useState({});
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);
  const save = async (e) => {
    e.preventDefault();
    if (busy) return;
    const patch = Object.fromEntries(Object.keys(typed).filter((k) => typed[k] !== had[k]).map((k) => [k, typed[k] === '' ? null : Number(typed[k])]));
    if (!Object.keys(patch).length) { onDone(); return; }
    setErr(''); setBusy(true);
    const r = await call('PUT', `/jobs/${encodeURIComponent(job.id)}/limits`, patch, { answer: true });
    setBusy(false);
    if (!r) return;                                   // (no answer at all: said already)
    if (r.refused) { setErr(r.refused); return; }
    const now = sizeWords(r.max_cpu, r.max_ram);
    toast(`${job.label || job.id}: ${now ? `at most ${now}` : 'no limits of its own'}`);
    onDone();
  };
  const field = (k, label, least, help) => (
    <div className="field">
      <label className="field-label" htmlFor={`lj-${k}`}>{label}</label>
      <input id={`lj-${k}`} data-first={k === first || undefined} type="number" inputMode="decimal" min={least} step="any" placeholder="no limit" aria-describedby={`lj-${k}-h`}
        value={typed[k] ?? had[k]} onChange={(e) => { setTyped({ ...typed, [k]: e.target.value }); setErr(''); }} />
      <span className="field-help" id={`lj-${k}-h`}>{help}</span>
    </div>
  );
  return (
    <form onSubmit={save}>
      {w && <p className="lim-job-now">Asked for {w.asked}.{w.used ? ` Uses ${w.used} now.` : ''}</p>}
      {field('max_cpu', 'CPU cores', 0.5, 'On average. loadcap slows it down to stay under this.')}
      {ram && field('max_ram', 'Memory (GB)', 0.1, 'If it uses more than this, it is ended.')}
      <p className="field-help">Counts from now on, for this job only. An empty field means no limit.</p>
      {err && <p className="text-bad small" role="alert">{err}</p>}
      <button type="submit" className="btn btn-primary" aria-disabled={busy || undefined}>{busy ? '…' : 'Set limits'}</button>
    </form>
  );
}
// its marks, as pills of JobFlags (Board.jsx): in every card, row and drawer
export function jobMarks(job, state) {
  if (job.state === 'finished') return [];
  return [...overUse(job.use).map((o) => ({ text: o.short, title: `Next time start it with ${o.flag}` })),
    ...jobNotes(job, state).filter((n) => n.short).map((n) => ({ text: n.short, title: n.long }))];
}
// ...and the sentences behind them, on the running card
export function JobNotes({ job }) {
  const { state } = useApp();
  return jobNotes(job, state).map((n) => <p key={n.key} className="job-note">{n.long}.</p>);
}
// the running card's line: Asked for … · Uses … · Limit … , then what else the lease holds
export function JobUse({ job, more }) {
  const w = useWords(job);
  return (
    <p className="job-res job-use"><span className="seps"><Seps>
      <>Asked for {w.asked}</>{w.used ? <>Uses {w.used}</> : null}{w.limit ? <>Limit {w.limit}</> : null}{more}
    </Seps></span></p>
  );
}
// the drawer's rows: [name, content]
export function useRows(job, state) {
  const w = useWords(job), notes = Object.fromEntries(jobNotes(job, state).map((n) => [n.key, n.long]));
  const notHeld = [notes.cpu, notes.max_ram].filter(Boolean);
  if (!w && !notHeld.length) return null;
  const over = overUse(job.use), limit = w ? w.limit : sizeWords(job.max_cpu, job.max_ram);
  return [
    ['Asked for', w && w.asked],
    ['Uses', w && <>{w.used || 'not measured yet'}{over.length > 0 && <span className="tone-watch">Far more than it asked for. Next time start it with <code className="lim-flag">{over.map((o) => o.flag).join(' ')}</code>.{notes.ram ? ` ${notes.ram}.` : ''}</span>}</>],
    ['Limit', notHeld.length ? <>{limit}<span className="tone-watch">{notHeld.join('. ')}.</span></> : limit],
  ].filter(([, v]) => v);
}
