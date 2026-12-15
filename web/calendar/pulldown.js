// Pull a bottom sheet or menu down to close it (same behaviour and threshold as the todo app).
// `getLayer()` returns the top open dialog or null. Starts only when the content is scrolled to the top.
export const PULL_CLOSE = 70;

export function initPullDown(getLayer) {
  let g = null;
  const scrolled = (el) => { for (; el && el !== document.body; el = el.parentElement) if (el.scrollTop > 0) return true; return false; };
  const drag = (l, dy) => { l.style.transition = 'none'; l.style.transform = dy ? `translateY(${dy}px)` : ''; };
  const snap = (l) => {
    l.style.transition = 'transform .2s var(--ease)';
    l.style.transform = '';
    setTimeout(() => { l.style.transition = ''; }, 220);
  };
  document.addEventListener('touchstart', (e) => {
    g = null;
    if (e.touches.length !== 1) return;
    const layer = getLayer();
    if (!layer || !layer.contains(e.target) || layer.classList.contains('drawer')) return;
    // A scrollable textarea keeps its own gesture.
    const ta = e.target.closest?.('textarea');
    if (scrolled(e.target) || (ta && ta.scrollHeight > ta.clientHeight)) return;
    g = { x: e.touches[0].clientX, y: e.touches[0].clientY, layer, on: false };
  }, { passive: true });
  document.addEventListener('touchmove', (e) => {
    if (!g) return;
    const t = e.touches[0], dx = t.clientX - g.x, dy = t.clientY - g.y;
    if (!g.on) {
      // Claim the gesture on the first downward move: later touchmoves are not cancelable once Chrome scrolls.
      if (Math.abs(dx) > 3 && Math.abs(dx) > Math.abs(dy)) { g = null; return; }
      if (dy < -1) { g = null; return; }
      if (dy < 1) return;
      g.on = true;
    }
    if (e.cancelable) e.preventDefault();
    drag(g.layer, Math.max(0, dy));
  }, { passive: false });
  const end = (e) => {
    if (!g) return;
    const { layer, on, y } = g;
    g = null;
    if (!on) return;
    const dy = (e.changedTouches?.[0]?.clientY ?? y) - y;
    if (e.type === 'touchend' && dy > PULL_CLOSE) {
      layer.style.transition = layer.style.transform = '';
      layer.close();
    } else snap(layer);
  };
  document.addEventListener('touchend', end);
  document.addEventListener('touchcancel', end);
}
