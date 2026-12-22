export class APIError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

/* 给每个请求加超时：隧道卡住时不会让按钮一直转圈。
   默认 15 秒，轮询这类允许更短，调用方可以传 timeout。 */
export async function api(path, options = {}) {
  const { method = "GET", body, timeout = 15000 } = options;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  let response;
  try {
    response = await fetch("/api/" + path, {
      method,
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    });
  } catch (error) {
    if (error.name === "AbortError") {
      throw new APIError("请求超时。网络或 SSH 隧道可能卡住了，稍后会自动重试。", 0);
    }
    throw new APIError("无法连接到控制台，请确认服务还在运行。", 0);
  } finally {
    clearTimeout(timer);
  }
  if (response.status === 401) {
    window.location.href = "/login";
    throw new APIError("需要登录", 401);
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const message =
      typeof data.error === "string"
        ? data.error
        : (data.error && data.error.message) || `请求失败（${response.status}）`;
    throw new APIError(message, response.status);
  }
  return data;
}
