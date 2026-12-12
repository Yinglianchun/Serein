export async function readMemoryPage(options, signal) {
  const response = await fetch("/__serein/live/memory-page", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(options),
    signal,
  });
  if (!response.ok) throw new Error("暂时没有读到这一页，请重试。");
  return response.json();
}

export function MemoryPager({ result, onPage, disabled }) {
  if (!result || result.count <= result.limit) return null;
  const pages = Math.ceil(result.count / result.limit);
  return (
    <nav className="memory-pager" aria-label="记忆翻页">
      <button type="button" disabled={disabled || result.page <= 1} onClick={() => onPage(result.page - 1)}>上一页</button>
      <span aria-live="polite">第 {result.page} / {pages} 页</span>
      <button type="button" disabled={disabled || result.page >= pages} onClick={() => onPage(result.page + 1)}>下一页</button>
    </nav>
  );
}
