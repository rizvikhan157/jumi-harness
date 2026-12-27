'use strict';

// Preload guard for allowlisted Node runner executions under --permission.
// Node's permission model restricts fs/child_process/addons but does not
// cover network; this guard denies network entry points in-process and is
// layered under a network namespace when the host supports one.

function deny(what) {
  const err = new Error('network_denied_by_runner:' + what);
  err.code = 'JUMI_NETWORK_DENIED';
  throw err;
}

function patch(obj, name) {
  try {
    if (obj && typeof obj[name] === 'function') {
      obj[name] = function () { return deny(name); };
    }
  } catch (e) { /* frozen/native object: leave as is */ }
}

try {
  const net = require('node:net');
  patch(net, 'connect');
  patch(net, 'createConnection');
  if (net.Socket && net.Socket.prototype) patch(net.Socket.prototype, 'connect');
  if (net.Socket && net.Socket.prototype) patch(net.Socket.prototype, 'resetAndDestroy');
} catch (e) { /* builtin unavailable */ }

try {
  const tls = require('node:tls');
  patch(tls, 'connect');
} catch (e) { /* builtin unavailable */ }

try {
  const dns = require('node:dns');
  for (const k of ['lookup', 'resolve', 'resolve4', 'resolve6', 'resolveAny', 'resolveCname', 'resolveMx', 'resolveTxt', 'resolveSrv', 'resolveNs']) {
    if (typeof dns[k] === 'function') patch(dns, k);
  }
  if (dns.promises) {
    for (const k of ['lookup', 'resolve']) {
      if (typeof dns.promises[k] === 'function') patch(dns.promises, k);
    }
  }
} catch (e) { /* builtin unavailable */ }

try {
  const dgram = require('node:dgram');
  patch(dgram, 'createSocket');
} catch (e) { /* builtin unavailable */ }

try {
  const http = require('node:http');
  patch(http, 'request');
  patch(http, 'get');
} catch (e) { /* builtin unavailable */ }

try {
  const https = require('node:https');
  patch(https, 'request');
  patch(https, 'get');
} catch (e) { /* builtin unavailable */ }

try {
  if (typeof globalThis.fetch === 'function') {
    globalThis.fetch = function () { return deny('fetch'); };
  }
} catch (e) { /* ignore */ }
