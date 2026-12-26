import { clerkMiddleware } from "@clerk/nextjs/server";
import { NextResponse } from "next/server";
import { oauthSignInRedirect } from "@/lib/server/oauth-redirect";
import { declaresOversizedBody, missingBodyLength } from "@/lib/server/request-limits";

function isAccountRoute(pathname: string): boolean {
  return ["/sign-in", "/sign-up", "/__clerk"].some(
    (path) => pathname === path || pathname.startsWith(`${path}/`)
  );
}

export default clerkMiddleware(async (auth, request) => {
  const pathname = request.nextUrl.pathname;
  // Next.js cuts proxy bodies at proxyClientMaxBodySize, silently and at a chunk boundary, and drops the length,
  // so no later check can tell a cut upload from a complete one. Refuse such bodies here, before they are read.
  if (pathname.startsWith("/api/") && declaresOversizedBody(request)) {
    return NextResponse.json({ error: "Request exceeds upload limit" }, { status: 413 });
  }
  if (missingBodyLength(request, pathname)) {
    return NextResponse.json({ error: "Send the request with a Content-Length" }, { status: 411 });
  }
  if (request.method === "POST" && /^\/api\/connectors\/events\/(gmail|github|google_drive|slack)$/.test(pathname)) return;
  if (isAccountRoute(pathname)) return;

  const { userId } = await auth();
  if (userId) return;

  if (request.method === "GET" && /^\/api\/connectors\/(gmail|github|google_drive|slack)\/callback$/.test(pathname)) {
    return oauthSignInRedirect(request);
  }

  if (pathname.startsWith("/api/")) {
    return NextResponse.json({ error: "Sign in to use FixFlow." }, { status: 401 });
  }

  return NextResponse.redirect(new URL("/sign-up", request.url));
});

export const config = {
  matcher: [
    "/((?!_next|[^?]*\\.(?:html?|css|js(?!on)|jpe?g|webp|png|gif|svg|ttf|woff2?|ico|csv|docx?|xlsx?|zip|webmanifest)).*)",
    "/(api|trpc)(.*)",
    "/__clerk/:path*",
  ],
};
