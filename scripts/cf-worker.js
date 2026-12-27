export default {
  async fetch(request, env, ctx) {
    return await handleRequest(request, ctx).catch(
      (err) => new Response(err.stack, { status: 500 })
    )
  }
}

async function probeRelease(url) {
  return fetch(url, {
    method: "HEAD",
    redirect: "manual",
    headers: {
      "User-Agent": "tur-cf-worker/1.0",
    },
  });
}

function isReleaseHit(response) {
  return response.status >= 200 && response.status < 400;
}

/**
 * Many more examples available at:
 *   https://developers.cloudflare.com/workers/examples
 * @param {Request} request
 * @param {ExecutionContext} ctx
 * @returns {Promise<Response>}
 */
async function handleRequest(request, ctx) {
  const reqUrl = new URL(request.url);
  const { pathname } = reqUrl;
  const pathArray = pathname.split("/");

  if (pathname.startsWith("/dists")) {
    const headers = new Headers();
    for (const name of ["If-Modified-Since", "If-None-Match", "Range"]) {
      const value = request.headers.get(name);
      if (value) {
        headers.set(name, value);
      }
    }
    return fetch("https://turdl.kcubeterm.com" + pathname, {
      method: request.method === "HEAD" ? "HEAD" : "GET",
      headers,
      cache: "no-store",
    });
  }

  if (pathname.startsWith("/pool")) {
    const cache = typeof caches !== "undefined" ? caches.default : null;
    const cacheKey = new Request(reqUrl.origin + pathname, { method: "GET" });
    if (cache) {
      const cached = await cache.match(cacheKey);
      if (cached) {
        return cached;
      }
    }

    const packageDebName = pathArray.at(-1);
    const packageDebNameModified = packageDebName.replaceAll(/[^a-zA-Z0-9-_+%]+/g, ".");
    const fallbackUrl = "https://github.com/termux-user-repository/dists/releases/download/0.1/" + packageDebNameModified;

    const packageArray = packageDebNameModified.split("_");
    const packageName = packageArray.at(0);
    const packageVersion = packageArray.at(1);

    const candidates = [];
    if (packageName && packageVersion) {
      // Try packages from tur-dists
      candidates.push(`https://github.com/tur-dists/${packageName}/releases/download/${packageVersion}/${packageDebNameModified}`);
    }
    if (packageName) {
      // Try the new package_name tag
      candidates.push(`https://github.com/termux-user-repository/dists/releases/download/${packageName}/${packageDebNameModified}`);
    }
    // Fallback to legacy 0.1 tag
    candidates.push(fallbackUrl);

    for (const url of candidates) {
      let response;
      try {
        response = await probeRelease(url);
      } catch (err) {
        return new Response(`Upstream GitHub probe failed: ${err.message}`, {
          status: 502,
          headers: { "Cache-Control": "no-store" },
        });
      }

      if (isReleaseHit(response)) {
        const redirectResp = new Response(null, {
          status: 302,
          headers: {
            "Location": url,
            "Cache-Control": "public, max-age=3600",
          },
        });
        if (cache && ctx && typeof ctx.waitUntil === "function") {
          ctx.waitUntil(cache.put(cacheKey, redirectResp.clone()));
        } else if (cache) {
          await cache.put(cacheKey, redirectResp.clone());
        }
        return redirectResp;
      }

      // Only fall through to the next candidate on 404.
      // If GitHub returns 429 or 5xx, return it instead of redirecting to legacy 0.1 (404).
      if (response.status !== 404) {
        const headers = new Headers({ "Cache-Control": "no-store" });
        const retryAfter = response.headers.get("Retry-After");
        if (retryAfter) {
          headers.set("Retry-After", retryAfter);
        }
        return new Response(`Upstream GitHub returned ${response.status}`, {
          status: response.status === 429 ? 429 : 502,
          headers,
        });
      }
    }

    return new Response("Not Found", {
      status: 404,
      headers: { "Cache-Control": "no-store" },
    });
  }

  return Response.redirect("https://github.com/termux-user-repository/tur", 302);
}
