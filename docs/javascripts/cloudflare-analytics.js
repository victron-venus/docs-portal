/*
 * Cloudflare Web Analytics bootstrap.
 *
 * Kept in a small module so the token lives in one reviewable place instead of
 * being repeated in every generated page. Cookieless: no visitor identifier is
 * stored or shared.
 *
 * The portal serves no Content-Security-Policy, so this adds no directive; if
 * one is ever introduced it must allow the beacon origin in `script-src` and
 * `https://cloudflareinsights.com` in `connect-src`.
 */
const BEACON = 'https://static.cloudflareinsights.com/beacon.min.js';
const TOKEN = '7ebefa349af04e8094da7cfcb8db175f';

const script = document.createElement('script');
script.type = 'module';
script.src = BEACON;
script.dataset.cfBeacon = JSON.stringify({ token: TOKEN });
document.head.append(script);
