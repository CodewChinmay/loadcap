// The finished jobs that GET /state leaves out (jobs_left_out): where they begin, and reading them page by page from GET /jobs.
// Pure functions, for the owner's own page only (controls.jsx imports this); tests/unit/test_dashboard_history.py runs them in node.
import { isNum } from './format.js';

export const endOf = (j) => [j.ended_at, j.updated_at, j.created_at].find(isNum) ?? 0;      // (the order of GET /jobs)
export const PAGE_MAX = 200;
export const WEEK_S = 7 * 86400;            // History shows the last 7 days, like GET /state

// Where the unbroken part of the finished jobs in `state` ends. It also has single older ones: the newest of each tab, and
// those with a lease. Behind such a one others can be missing, so they don't count.
export function sentUntil(state) {
  const tabs = new Set(), leased = new Set((state.leases || []).filter((l) => l && (l.status === 'granted' || l.status === 'queued')).map((l) => l.job_id));
  const done = (state.jobs || []).filter((j) => j && j.state === 'finished').sort((a, b) => endOf(b) - endOf(a));
  let until = null;
  for (const j of done) {
    if (leased.has(j.id)) continue;
    if (j.tab_id != null && !tabs.has(j.tab_id)) { tabs.add(j.tab_id); continue; }
    until = endOf(j);
  }
  return until ?? (done.length ? endOf(done[0]) : 0) + 1;
}

// get(time, id) returns a page of GET /jobs, or null on failure. Skip pages of jobs we already have.
// Start at the time from sentUntil, then resume with the last page's {time, id}. A null result means retry.
export async function readOlder(get, before, known, now) {
  // Re-read the state boundary once, since the state may include only some of the jobs at that time.
  if (isNum(before)) before = { time: before + Math.max(1, before) * Number.EPSILON };
  const seen = new Set([before.id]);
  for (;;) {
    const page = await get(before.time, before.id);
    if (!Array.isArray(page)) return null;
    const rows = page.filter((j) => !known.has(j.id) && j.updated_at > now - WEEK_S);
    const tail = page[page.length - 1];
    if (page.length < PAGE_MAX || endOf(tail) < now - WEEK_S) return { rows, before: null };
    if (seen.has(tail.id)) return null;  // a stale page must not send us around again
    seen.add(tail.id);
    before = { time: endOf(tail), id: tail.id };
    if (rows.length) return { rows, before };
  }
}
