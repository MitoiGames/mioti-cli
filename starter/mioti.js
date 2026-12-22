// Optional local helpers. No account, platform bridge or network is required.
export function localSlot(game, slot = 'progress') {
  const key = 'mioti:' + encodeURIComponent(game) + ':' + encodeURIComponent(slot);
  return {
    read(fallback = null) {
      try { return JSON.parse(localStorage.getItem(key)) ?? fallback; }
      catch { return fallback; }
    },
    write(value) {
      try { localStorage.setItem(key, JSON.stringify(value)); return true; }
      catch { return false; }
    }
  };
}

// Send the current CSS pixel dimensions on startup and on frame resize.
export function onSize(element, callback) {
  const observer = new ResizeObserver(([entry]) => {
    const { width, height } = entry.contentRect;
    callback(width, height);
  });
  observer.observe(element);
  return () => observer.disconnect();
}
