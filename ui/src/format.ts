// Human-readable byte sizes: 613 B, 12.3 KB, 100 MB, 1.2 GB, 3 TB.
export function fmtBytes(n: number | null | undefined): string {
  if (n === null || n === undefined) return "—";
  if (n < 1024) return `${n} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let v = n / 1024;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toFixed(v >= 100 ? 0 : 1)} ${units[i]}`;
}

// Code-point count. The server's *_chars count code points; JS .length
// counts UTF-16 units — fingerprints and sizes mix the two (a body's own
// length vs. its withheld size), so anything that must agree across a
// projection counts code points
export function charCount(s: string): number {
  let n = s.length;
  for (let i = 0; i < n; i++) {
    const c = s.charCodeAt(i);
    if (c >= 0xd800 && c <= 0xdbff) n--; // a leading surrogate starts a pair
  }
  return n;
}
