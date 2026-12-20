// Two views of one chat that scroll together: the phone's feed and the panel's #log. Their rows differ in height (the
// panel draws the judge's card and the steps under a message), so a position is sent as a place inside a message, not
// as pixels. It is read at a line that slides from the top of the view to its bottom as the view scrolls from start to
// end, so both reach their ends together.
//   el(): the scroller (it may be redrawn), rows(): [[message id, element], ...] in order, send(pos): to the other view
window.pairScroll = (el, rows, send) => {
  let applied = null, last = {end: true}, queued = false;
  const marks = box => {  // [id, y] of every message in scroll coordinates, between the content's two ends
    const y0 = box.getBoundingClientRect().top - box.scrollTop;
    return [[null, 0], ...rows().map(([id, r]) => [id, r.getBoundingClientRect().top - y0]), [undefined, box.scrollHeight]];
  };
  const room = box => box ? box.scrollHeight - box.clientHeight : 0;
  function where() {
    const box = el(), max = room(box); if (max < 2 || !box.clientHeight) return null;
    if (max - box.scrollTop < 2) return {end: true};
    const y = box.scrollTop * box.scrollHeight / max, m = marks(box);
    let i = m.length - 2; while (i > 0 && m[i][1] > y) i--;
    return {id: m[i][0], at: (y - m[i][1]) / Math.max(1, m[i + 1][1] - m[i][1])};
  }
  function apply(pos) {
    last = pos || last;
    const box = el(), max = room(box); if (max < 2 || !box.clientHeight) return false;
    let top = max;
    if (!last.end) {
      const m = marks(box), i = m.findIndex(x => x[0] === last.id); if (i < 0) return false;
      top = (m[i][1] + last.at * (m[i + 1][1] - m[i][1])) * max / box.scrollHeight;
    }
    box.scrollTop = top; applied = box.scrollTop;  // its own scroll event is an echo, not the reader
    return true;
  }
  function moved() {
    if (queued) return; queued = true;
    requestAnimationFrame(() => {
      queued = false; const box = el(); if (!box || (applied !== null && Math.abs(box.scrollTop - applied) < 1.5)) return;
      applied = null; const pos = where(); if (pos) send(last = pos);
    });
  }
  const grown = () => applied !== null ? apply() : moved();  // a picture came in and pushed the rows apart
  // Text reflows when the demo switches layouts. Retain the message being read, or follow the end.
  window.addEventListener("resize", () => apply());
  return {apply, moved, grown, where};
};
