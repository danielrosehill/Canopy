// Canopy Inbox service worker. Its one job: take the phone's Share sheet POST to /share and send it on
// to /api/items as a same-origin request with the X-Canopy-Inbox header, which a form on another site
// cannot add. Nothing is cached, so the page is always current.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method === "POST" && url.pathname === "/share") {
    event.respondWith(forward(event.request));
  }
});

async function forward(request) {
  try {
    const form = await request.formData();
    form.set("source", "share");
    const r = await fetch("/api/items", {
      method: "POST", body: form, credentials: "same-origin", headers: { "X-Canopy-Inbox": "1" },
    });
    if (r.status === 401) return Response.redirect("/login", 303);
    const out = await r.json().catch(() => ({}));
    return Response.redirect(r.ok ? `/?shared=${out.id}` : `/?error=${encodeURIComponent(out.error || r.status)}`, 303);
  } catch (e) {
    return Response.redirect(`/?error=${encodeURIComponent(String(e))}`, 303);
  }
}
