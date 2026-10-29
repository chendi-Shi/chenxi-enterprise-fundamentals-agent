"use strict";
// A bounded, user-triggered health check. Never retries an authenticated write.
const ChenxiConnection = (() => {
  const cancelled = () => new DOMException("Connection cancelled", "AbortError");
  async function waitForReady({signal, onProgress = () => {}, fetchImpl = fetch,
      now = Date.now, maxWaitMs = 90000, attemptMs = 20000, retryMs = 2000,
      sleep = ms => new Promise(resolve => setTimeout(resolve, ms))} = {}) {
    if (!Number.isFinite(maxWaitMs) || maxWaitMs < 1 || maxWaitMs > 90000 ||
        !Number.isFinite(attemptMs) || attemptMs < 1 || attemptMs > 20000 ||
        !Number.isFinite(retryMs) || retryMs < 0 || retryMs > 2000) {
      throw new Error("连接等待配置无效。");
    }
    const start = now(), deadline = start + maxWaitMs;
    for (let attempt = 1; attempt <= 5 && now() < deadline; attempt++) {
      if (signal?.aborted) throw cancelled();
      onProgress({attempt, elapsedSeconds: Math.floor((now() - start) / 1000)});
      const controller = new AbortController();
      let timer, rejectCancellation;
      const abort = () => { controller.abort(); rejectCancellation?.(cancelled()); };
      const cancellation = new Promise((_, reject) => { rejectCancellation = reject; });
      signal?.addEventListener("abort", abort, {once:true});
      try {
        const timeout = new Promise((_, reject) => {
          timer = setTimeout(() => { controller.abort(); reject(new Error("health_timeout")); },
            Math.min(attemptMs, Math.max(1, deadline - now())));
        });
        const response = await Promise.race([
          fetchImpl("/health", {method:"GET", credentials:"omit", cache:"no-store", redirect:"error", signal:controller.signal}),
          timeout, cancellation,
        ]);
        if (signal?.aborted) throw cancelled();
        if (response.status === 200) return {attempts:attempt, elapsedMs:now() - start};
        if (![408, 425, 429, 502, 503, 504].includes(response.status)) {
          const error = new Error("服务健康检查未通过，请联系运行负责人。");
          error.permanent = true;
          throw error;
        }
      } catch (error) {
        if (signal?.aborted) throw cancelled();
        if (error.permanent) throw error;
      } finally {
        clearTimeout(timer);
        signal?.removeEventListener("abort", abort);
      }
      if (attempt < 5 && now() < deadline) await sleep(Math.min(retryMs, deadline - now()));
    }
    if (signal?.aborted) throw cancelled();
    throw new Error("服务在本次连接等待内未就绪，请稍后重新连接。未提交研究任务，也未调用模型。");
  }
  return {waitForReady};
})();
if (typeof module !== "undefined" && module.exports) module.exports = ChenxiConnection;
