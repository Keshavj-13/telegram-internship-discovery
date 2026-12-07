import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';
import makeWASocket, {
  DisconnectReason,
  fetchLatestBaileysVersion,
  useMultiFileAuthState,
} from '@whiskeysockets/baileys';
import pino from 'pino';
import qrcode from 'qrcode-terminal';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const INTERN_DIR = path.resolve(__dirname, '..', '..');
const AUTH_DIR = path.join(INTERN_DIR, '.whatsapp-baileys-auth');
const OUT_JSON = path.join(INTERN_DIR, 'chats', 'whatsapp_channels.json');
const OUT_MD = path.join(INTERN_DIR, 'chats', 'whatsapp_channels_latest.md');

const CHANNELS = [
  { code: '0029Va6I79K60eBfQ92DwH0W', fallbackName: 'Krishan Kumar - Jobs & Internships Updates' },
  { code: '0029VamO3lQKbYMQCXe5Zt14', fallbackName: 'Job Opportunities - Internships, Freshers & Experienced' },
  { code: '0029Va6rl972UPBNla83Jg3M', fallbackName: 'Jobs & Walk Ins' },
  { code: '0029VbDBB5yDTkK3UVaf4642', fallbackName: 'Jobs, Internships & Competitions.' },
];

const URL_RE = /https?:\/\/[^\s<>\"')\]]+/g;

function extractTextFromProto(msgObj) {
  if (!msgObj) return '';
  const m = msgObj.ephemeralMessage?.message || msgObj.viewOnceMessage?.message || msgObj;
  return (
    m.conversation ||
    m.extendedTextMessage?.text ||
    m.imageMessage?.caption ||
    m.videoMessage?.caption ||
    m.documentMessage?.caption ||
    ''
  ).trim();
}

function saveOutputs(newPosts) {
  fs.mkdirSync(path.dirname(OUT_JSON), { recursive: true });
  const existing = new Map();
  if (fs.existsSync(OUT_JSON)) {
    try {
      const prev = JSON.parse(fs.readFileSync(OUT_JSON, 'utf8'));
      for (const p of prev.posts || []) existing.set(p.id, p);
    } catch {
      // ignore corrupt previous file
    }
  }
  let added = 0;
  for (const p of newPosts) {
    if (!existing.has(p.id)) added += 1;
    existing.set(p.id, p);
  }
  const allPosts = [...existing.values()].sort((a, b) => (b.timestamp || '').localeCompare(a.timestamp || ''));
  fs.writeFileSync(OUT_JSON, JSON.stringify({ updated_at: new Date().toISOString(), posts: allPosts }, null, 2), 'utf8');

  const md = [`# WhatsApp Channels Digest (${new Date().toISOString().slice(0, 16).replace('T', ' ')} UTC)`, ''];
  for (const ch of CHANNELS) {
    const chPosts = allPosts.filter((p) => p.channel_id === ch.code);
    const title = chPosts[0]?.channel_name || ch.fallbackName;
    md.push(`## ${title} (\`${ch.code}\`) — ${chPosts.length} posts`, '');
    for (const p of chPosts.slice(0, 30)) {
      const dateStr = p.timestamp ? p.timestamp.slice(0, 16).replace('T', ' ') : 'unknown';
      const snippet = p.text.replace(/\s+/g, ' ').slice(0, 500);
      md.push(`- **[${dateStr}]** ${snippet}`);
      for (const u of p.urls) md.push(`  - ${u}`);
    }
    md.push('');
  }
  fs.writeFileSync(OUT_MD, md.join('\n'), 'utf8');
  return { total: allPosts.length, added };
}

async function run() {
  fs.mkdirSync(AUTH_DIR, { recursive: true });
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  const { version } = await fetchLatestBaileysVersion();
  const listenSeconds = Number(process.argv[2] || 0);

  const jidToChannel = new Map();

  const connect = () => {
    const sock = makeWASocket({
      version,
      auth: state,
      logger: pino({ level: 'silent' }),
      syncFullHistory: false,
      markOnlineOnConnect: false,
    });

    sock.ev.on('creds.update', saveCreds);

    // Strictly ignore all non-newsletter JIDs (never touch personal chats or groups).
    sock.ev.on('messages.upsert', ({ messages }) => {
      const captured = [];
      for (const msg of messages || []) {
        const jid = msg.key?.remoteJid || '';
        if (!jid.endsWith('@newsletter')) continue;
        const ch = jidToChannel.get(jid);
        if (!ch) continue;
        const text = extractTextFromProto(msg.message);
        if (!text) continue;
        const urls = [...new Set(text.match(URL_RE) || [])];
        const ts = msg.messageTimestamp ? new Date(Number(msg.messageTimestamp) * 1000).toISOString() : new Date().toISOString();
        const id = crypto.createHash('sha256').update(`${jid}:${msg.key?.id || text}`).digest('hex').slice(0, 16);
        captured.push({
          id,
          channel_id: ch.code,
          channel_jid: jid,
          channel_name: ch.name,
          timestamp: ts,
          text,
          urls,
        });
      }
      if (captured.length > 0) {
        const { total, added } = saveOutputs(captured);
        console.log(`Captured ${added} new channel posts (total stored: ${total})`);
      }
    });

    sock.ev.on('connection.update', async (update) => {
      const { connection, lastDisconnect, qr } = update;
      if (qr) {
        console.log('\nScan QR in WhatsApp (Linked Devices):');
        qrcode.generate(qr, { small: true });
      }
      if (connection === 'open') {
        for (const ch of CHANNELS) {
          const meta = await sock.newsletterMetadata('invite', ch.code);
          jidToChannel.set(meta.id, { code: ch.code, name: meta.name || ch.fallbackName });
          await sock.subscribeNewsletterUpdates(meta.id);
          console.log(`Subscribed live: ${meta.id} (${ch.fallbackName})`);
        }
        const timer = setInterval(async () => {
          for (const jid of jidToChannel.keys()) {
            try {
              await sock.subscribeNewsletterUpdates(jid);
            } catch {
              // ignore transient renewal errors
            }
          }
        }, 75_000);

        if (listenSeconds > 0) {
          setTimeout(async () => {
            clearInterval(timer);
            await sock.ws?.close();
            process.exit(0);
          }, listenSeconds * 1000);
        }
      }
      if (connection === 'close') {
        const code = lastDisconnect?.error?.output?.statusCode;
        if (code === DisconnectReason.loggedOut) {
          console.error('Logged out. Delete .whatsapp-baileys-auth and re-scan QR.');
          process.exit(1);
        }
        connect();
      }
    });
  };

  connect();
}

run().catch((e) => {
  console.error(e);
  process.exit(1);
});
