(() => {
  const send = (kind, reason, target, links) => {
    const error = reason instanceof Error ? reason : undefined;
    const message = error?.message ?? (typeof reason === "string" ? reason :
      target ? "Could not load " + target.tagName.toLowerCase() : "Browser error");
    void fetch("/api/telemetry/browser", {
      method: "POST",
      keepalive: true,
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        kind, page: location.pathname, message: message.slice(0, 2400), stack: error?.stack?.slice(0, 2800),
        ...links,
      }),
    }).catch(() => {});
  };
  window.addEventListener("error", (event) => {
    if (event instanceof ErrorEvent) send("error", event.error ?? event.message);
    else if (event.target instanceof HTMLElement) send("error", undefined, event.target);
  }, true);
  window.addEventListener("unhandledrejection", (event) => send("unhandled_rejection", event.reason));
  window.addEventListener("classeur:chat-error", ({detail}) => {
    if (detail) send("chat_error", detail.error, null, {
      conversation_id: detail.conversationId, related_request_id: detail.requestId,
    });
  });
  window.addEventListener("classeur:api-error", ({detail}) => {
    if (detail) send("api_error", detail.message, null, {
      related_request_id: detail.requestId,
      details: {method: detail.method, path: detail.path, status: detail.status},
    });
  });
  window.addEventListener("classeur:render-error", ({detail}) => {
    if (detail) send("render_error", detail.error, null, {
      stack: detail.componentStack ? String(detail.componentStack).slice(0, 2800) : undefined,
    });
  });
})();
