// Data sources. LOCAL: GET /state once, then SSE /stream (events `state`, `sys`) while the tab is visible.
// PUBLIC: poll /api/snapshot at most every 60 s, and not at all while the tab is hidden.
// Each build references only one of these. since: when the coordinator last said something, while it doesn't answer; else null.
import { useEffect, useState } from 'react';

export function useLocalData() {
  const [state, setState] = useState(null);
  const [conn, setConn] = useState('connecting'); // connecting | connected | disconnected
  const [mock, setMock] = useState(false);
  const [since, setSince] = useState(null);

  useEffect(() => {
    let stopped = false;
    let es = null;
    let retryTimer = null;
    let watchdog = null;
    let delay = 1000;
    let lastMsg = Date.now();
    let heard = null;                                // (lastMsg also counts the watchdog's own tries)

    // Dev fixture: ?mock=1 (never fetches anything from the coordinator).
    if (new URLSearchParams(window.location.search).get('mock')) {
      let tick = null;
      import('./mock.js').then((m) => {
        if (stopped) return;
        setMock(true);
        setState(m.makeMockState());
        setConn('connected');
        // ?still=1 freezes the fixture (deterministic screenshots)
        if (!new URLSearchParams(window.location.search).get('still')) tick = setInterval(() => setState((s) => (s ? m.tickMock(s) : s)), 2000);
      });
      return () => { stopped = true; clearInterval(tick); };
    }

    const markMsg = () => { lastMsg = heard = Date.now(); setSince(null); };
    const lost = () => { setConn('disconnected'); setSince(heard); };

    fetch('/state', { cache: 'no-store' })
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(r.status))))
      .then((s) => { if (!stopped) { markMsg(); setState((cur) => cur || s); } })
      .catch(() => {});

    function open() {
      if (stopped || document.hidden) return;
      clearTimeout(retryTimer);
      if (es) es.close();
      es = new EventSource('/stream');
      lastMsg = Date.now();
      es.onopen = () => { delay = 1000; markMsg(); setConn('connected'); };
      es.addEventListener('state', (e) => {
        markMsg();
        try { setState(JSON.parse(e.data)); setConn('connected'); } catch { /* ignore bad frame */ }
      });
      es.addEventListener('sys', (e) => {
        markMsg();
        try {
          const d = JSON.parse(e.data);
          setConn('connected');
          setState((s) => (s ? { ...s, mac: d.mac ?? s.mac, guard: d.guard ?? s.guard, heat: 'heat' in d ? d.heat : s.heat, cpu_cap: 'cpu_cap' in d ? d.cpu_cap : s.cpu_cap,
            limits: d.limits ?? s.limits, jobs: d.use ? s.jobs.map((j) => (d.use[j.id] || j.use ? { ...j, use: d.use[j.id] || null } : j)) : s.jobs, sys_ts: d.ts } : s));
        } catch { /* ignore */ }
      });
      es.onerror = () => {
        lost();
        // The browser retries on its own unless the stream is CLOSED; then we do it.
        if (es.readyState === 2) reconnectLater();
      };
    }

    function reconnectLater() {
      clearTimeout(retryTimer);
      retryTimer = setTimeout(open, delay);
      delay = Math.min(delay * 2, 15000);
    }

    // A browser keeps at most six connections to one address, over all its tabs: with six streams open, no click got through.
    // So a tab in the background closes its own.
    const onVisibility = () => { if (!document.hidden) open(); else if (es) es.close(); };
    document.addEventListener('visibilitychange', onVisibility);

    open();
    // `sys` arrives every 2 s; 10 s of silence (e.g. after the Mac wakes) means the stream is dead.
    watchdog = setInterval(() => {
      if (!document.hidden && Date.now() - lastMsg > 10000) { lost(); lastMsg = Date.now(); open(); }
    }, 3000);

    return () => {
      stopped = true;
      clearTimeout(retryTimer);
      clearInterval(watchdog);
      document.removeEventListener('visibilitychange', onVisibility);
      if (es) es.close();
    };
  }, []);

  return { state, conn, mock, since };
}

export function usePublicData() {
  const [state, setState] = useState(null);
  const [conn, setConn] = useState('connecting'); // connecting | snapshot | stale
  useEffect(() => {
    let stopped = false;
    let last = 0;
    const load = () => {
      last = Date.now();
      return fetch('/api/snapshot', { cache: 'no-store' })
        .then((r) => (r.ok ? r.json() : Promise.reject(new Error(r.status))))
        .then((s) => { if (!stopped) { setState(s); setConn('snapshot'); } })
        .catch(() => { if (!stopped) setConn('stale'); });
    };
    // Due when visible and 60 s have passed since the last fetch (so hide/show flips never fetch more often).
    const maybeLoad = () => { if (!document.hidden && Date.now() - last >= 60000) load(); };
    load();
    const t = setInterval(maybeLoad, 5000);
    document.addEventListener('visibilitychange', maybeLoad);
    return () => { stopped = true; clearInterval(t); document.removeEventListener('visibilitychange', maybeLoad); };
  }, []);
  return { state, conn, mock: false };
}
