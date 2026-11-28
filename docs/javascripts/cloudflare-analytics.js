/*
 * Cloudflare Web Analytics bootstrap.
 *
 * The beacon is loaded as a module so that a Content-Security-Policy on the
 * generated site can allow exactly one remote origin, and so that the token
 * stays in one reviewable place instead of being repeated in every page.
 * Cookieless: no visitor identifier is stored or shared.
 */
const BEACON = 'https://static.cloudflareinsights.com/beacon.min.js';
const TOKEN = '7ebefa349af04e8094da7cfcb8db175f';

const script = document.createElement('script');
script.type = 'module';
script.src = BEACON;
script.dataset.cfBeacon = JSON.stringify({ token: TOKEN });
document.head.append(script);
