/**
 * RFC 8291 (aes128gcm) + RFC 8292 (VAPID ES256) Web Push sender (#2551).
 *
 * Uses Node built-in modules only (crypto, fs, url) and global fetch.
 * When imported as a module, exports pure functions `encrypt` and
 * `vapidAuthorization` without reading stdin or sending requests.
 * When executed directly, reads JSON from stdin and writes exactly one
 * JSON line (`{"status": <code>}` or `{"error": "<name>"}`) to stdout.
 */

import crypto from 'node:crypto';
import fs from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';

const RECORD_SIZE = 4096;
const PADDING_DELIMITER = 0x02;
const DEFAULT_TTL = 43200;
const VAPID_TTL_SECONDS = 3600;
const LOOPBACK_ENV = 'ORCBOARD_WEB_PUSH_TEST_LOOPBACK';
const SAFE_ERR_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

const KEY_INFO_PREFIX = Buffer.from('WebPush: info\0', 'ascii');
const CEK_INFO = Buffer.from('Content-Encoding: aes128gcm\0', 'ascii');
const NONCE_INFO = Buffer.from('Content-Encoding: nonce\0', 'ascii');

function toBuffer(value, encoding) {
  if (Buffer.isBuffer(value)) {
    return value;
  }
  if (value instanceof Uint8Array) {
    return Buffer.from(value.buffer, value.byteOffset, value.byteLength);
  }
  if (typeof value === 'string') {
    return Buffer.from(value, encoding);
  }
  throw new TypeError('Expected Buffer, Uint8Array, or string');
}

function decodeB64UrlStrict(text, expectedLength) {
  if (typeof text !== 'string' || !/^[A-Za-z0-9_-]+$/.test(text)) {
    throw new TypeError('Invalid base64url key');
  }
  const buf = Buffer.from(text, 'base64url');
  if (buf.toString('base64url') !== text) {
    throw new TypeError('Non-canonical base64url key');
  }
  if (expectedLength !== undefined && buf.length !== expectedLength) {
    throw new RangeError(`Expected ${expectedLength} bytes, got ${buf.length}`);
  }
  return buf;
}

function derivePublicKey(privateKeyBuf) {
  const ecdh = crypto.createECDH('prime256v1');
  ecdh.setPrivateKey(privateKeyBuf);
  return ecdh.getPublicKey(null, 'uncompressed');
}

/**
 * Encrypt plaintext according to RFC 8291 and RFC 8188 (aes128gcm single record).
 *
 * @param {object} params
 * @param {Buffer|Uint8Array} params.plaintext UTF-8 payload bytes.
 * @param {string} params.p256dh Receiver P-256 uncompressed public key (base64url).
 * @param {string} params.auth Receiver 16-byte auth secret (base64url).
 * @param {Buffer|Uint8Array} [params.salt] Optional 16-byte salt (for deterministic tests).
 * @param {Buffer|Uint8Array} [params.senderPrivateKey] Optional 32-byte sender private key.
 * @returns {Buffer} Complete aes128gcm encrypted payload (header + single record).
 */
export function encrypt({ plaintext, p256dh, auth, salt, senderPrivateKey }) {
  const plaintextBuf = toBuffer(plaintext, 'utf8');
  const uaPublic = decodeB64UrlStrict(p256dh, 65);
  if (uaPublic[0] !== 0x04) {
    throw new RangeError('Receiver public key must be uncompressed P-256 point');
  }
  const authSecret = decodeB64UrlStrict(auth, 16);

  const saltBuf = salt !== undefined && salt !== null ? toBuffer(salt, 'base64url') : crypto.randomBytes(16);
  if (saltBuf.length !== 16) {
    throw new RangeError('Salt must be 16 bytes');
  }

  const ecdh = crypto.createECDH('prime256v1');
  if (senderPrivateKey !== undefined && senderPrivateKey !== null) {
    const privBuf = toBuffer(senderPrivateKey, 'base64url');
    if (privBuf.length !== 32) {
      throw new RangeError('Sender private key must be 32 bytes');
    }
    ecdh.setPrivateKey(privBuf);
  } else {
    ecdh.generateKeys();
  }
  const asPublic = ecdh.getPublicKey(null, 'uncompressed');
  const sharedSecret = ecdh.computeSecret(uaPublic);

  const keyInfo = Buffer.concat([KEY_INFO_PREFIX, uaPublic, asPublic]);
  const ikm = Buffer.from(crypto.hkdfSync('sha256', sharedSecret, authSecret, keyInfo, 32));
  const cek = Buffer.from(crypto.hkdfSync('sha256', ikm, saltBuf, CEK_INFO, 16));
  const nonce = Buffer.from(crypto.hkdfSync('sha256', ikm, saltBuf, NONCE_INFO, 12));

  const header = Buffer.alloc(21 + asPublic.length);
  saltBuf.copy(header, 0);
  header.writeUInt32BE(RECORD_SIZE, 16);
  header[20] = asPublic.length;
  asPublic.copy(header, 21);

  const padded = Buffer.concat([plaintextBuf, Buffer.from([PADDING_DELIMITER])]);
  const cipher = crypto.createCipheriv('aes-128-gcm', cek, nonce);
  const encrypted = Buffer.concat([cipher.update(padded), cipher.final()]);
  const tag = cipher.getAuthTag();

  return Buffer.concat([header, encrypted, tag]);
}

/**
 * Build RFC 8292 VAPID Authorization header (`vapid t=<jwt>, k=<publicKey>`).
 *
 * @param {object} params
 * @param {string} params.endpoint Push subscription endpoint URL.
 * @param {string} params.subject VAPID subject (`mailto:...` or `https://...`).
 * @param {string} params.publicKey Uncompressed 65-byte P-256 public key (base64url).
 * @param {string} params.privateKey 32-byte P-256 private key scalar (base64url).
 * @returns {string} Authorization header value.
 */
export function vapidAuthorization({ endpoint, subject, publicKey, privateKey }) {
  const parsed = new URL(endpoint);
  const pubBuf = decodeB64UrlStrict(publicKey, 65);
  if (pubBuf[0] !== 0x04) {
    throw new RangeError('VAPID public key must be uncompressed P-256 point');
  }
  const privBuf = decodeB64UrlStrict(privateKey, 32);

  const keyObj = crypto.createPrivateKey({
    key: {
      kty: 'EC',
      crv: 'P-256',
      x: pubBuf.subarray(1, 33).toString('base64url'),
      y: pubBuf.subarray(33, 65).toString('base64url'),
      d: privBuf.toString('base64url'),
    },
    format: 'jwk',
  });

  const jwtHeader = Buffer.from(JSON.stringify({ typ: 'JWT', alg: 'ES256' }), 'utf8').toString('base64url');
  const claims = {
    aud: parsed.origin,
    exp: Math.floor(Date.now() / 1000) + VAPID_TTL_SECONDS,
    sub: subject,
  };
  const jwtClaims = Buffer.from(JSON.stringify(claims), 'utf8').toString('base64url');
  const signingInput = `${jwtHeader}.${jwtClaims}`;

  const signature = crypto.sign('sha256', Buffer.from(signingInput, 'ascii'), {
    key: keyObj,
    dsaEncoding: 'ieee-p1363',
  });

  return `vapid t=${signingInput}.${signature.toString('base64url')}, k=${publicKey}`;
}

function validateEndpointUrl(endpoint) {
  if (typeof endpoint !== 'string' || !endpoint) {
    throw new TypeError('Missing endpoint');
  }
  const url = new URL(endpoint);
  if (url.protocol === 'https:') {
    return url;
  }
  if (
    process.env[LOOPBACK_ENV] === '1' &&
    url.protocol === 'http:' &&
    url.hostname === '127.0.0.1' &&
    url.port !== ''
  ) {
    return url;
  }
  throw new TypeError('Disallowed endpoint URL');
}

function readAndVerifyKeyFile(keyFilePath) {
  if (typeof keyFilePath !== 'string' || !keyFilePath) {
    throw new TypeError('Missing key_file');
  }
  const raw = JSON.parse(fs.readFileSync(keyFilePath, 'utf8'));
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new TypeError('Invalid key file object');
  }
  const { subject, public_key: publicKey, private_key: privateKey } = raw;
  if (typeof subject !== 'string' || typeof publicKey !== 'string' || typeof privateKey !== 'string') {
    throw new TypeError('Invalid key file fields');
  }
  if (!subject.startsWith('mailto:') && !subject.startsWith('https://')) {
    throw new TypeError('Invalid VAPID subject');
  }
  const pubBuf = decodeB64UrlStrict(publicKey, 65);
  if (pubBuf[0] !== 0x04) {
    throw new RangeError('Invalid VAPID public key');
  }
  const privBuf = decodeB64UrlStrict(privateKey, 32);
  const derivedPub = derivePublicKey(privBuf);
  if (!derivedPub.equals(pubBuf)) {
    return { mismatch: true };
  }
  return { mismatch: false, subject, publicKey, privateKey };
}

function safeErrorType(err) {
  const name = err && typeof err.name === 'string' ? err.name : '';
  if (SAFE_ERR_NAME_RE.test(name)) {
    return name;
  }
  const ctorName = err && err.constructor && typeof err.constructor.name === 'string' ? err.constructor.name : '';
  if (SAFE_ERR_NAME_RE.test(ctorName)) {
    return ctorName;
  }
  return 'Error';
}

async function runMain() {
  try {
    const input = JSON.parse(fs.readFileSync(0, 'utf8'));
    if (!input || typeof input !== 'object' || Array.isArray(input)) {
      throw new TypeError('Invalid input object');
    }
    const url = validateEndpointUrl(input.endpoint);
    const key = readAndVerifyKeyFile(input.key_file);
    if (key.mismatch) {
      process.stdout.write(JSON.stringify({ error: '密钥不配对' }) + '\n');
      return;
    }
    if (typeof input.payload !== 'string') {
      throw new TypeError('Invalid payload');
    }
    const ttl = Number.isInteger(input.ttl) && input.ttl >= 0 ? input.ttl : DEFAULT_TTL;

    const body = encrypt({
      plaintext: Buffer.from(input.payload, 'utf8'),
      p256dh: input.p256dh,
      auth: input.auth,
    });
    const authorization = vapidAuthorization({
      endpoint: url.href,
      subject: key.subject,
      publicKey: key.publicKey,
      privateKey: key.privateKey,
    });

    const response = await fetch(url.href, {
      method: 'POST',
      redirect: 'error',
      headers: {
        Authorization: authorization,
        'Content-Encoding': 'aes128gcm',
        TTL: String(ttl),
        Urgency: 'normal',
        'Content-Type': 'application/octet-stream',
      },
      body,
    });
    await response.body?.cancel();
    process.stdout.write(JSON.stringify({ status: response.status }) + '\n');
  } catch (err) {
    process.stdout.write(JSON.stringify({ error: safeErrorType(err) }) + '\n');
  }
}

function isDirectExecution() {
  if (!process.argv[1]) {
    return false;
  }
  try {
    return fs.realpathSync(fileURLToPath(import.meta.url)) === fs.realpathSync(process.argv[1]);
  } catch {
    return false;
  }
}

if (isDirectExecution()) {
  await runMain();
}
