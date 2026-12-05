import { render } from 'preact';
import { useCallback, useEffect, useRef, useState } from 'preact/hooks';
import { finalizeEvent, generateSecretKey, getEventHash, getPublicKey, nip19, verifyEvent } from 'nostr-tools';
import { QRScanner } from './components/mesh/QRScanner';
import { bytesToHex, hexToBytes } from './services/nostr/events';
import { createGiftWrap, createRumor, createSeal, openSeal, unwrapGiftWrap } from './services/nostr/nip17';
import type { NostrEvent } from './services/nostr/types';
import './mish-event.css';

type Enrollment = { event_id: string; relay: string; expires_at: number };
type Message = { id: string; author: string; text: string; channel: 'Room' | 'DM' };
type Session = { profile: Enrollment; key: Uint8Array };
const now = () => Math.floor(Date.now() / 1000);
const bytes = (text: string) => new TextEncoder().encode(text).length;
const validText = (text: unknown): text is string =>
  typeof text === 'string' && text.trim().length > 0 && bytes(text) <= 160;

function readEnrollment(raw: string): Enrollment {
  if (bytes(raw) > 2048) throw new Error('The enrollment QR is too large.');
  const value = JSON.parse(raw);
  if (value?.type !== 'mish.local-event' || value.version !== 1 ||
      typeof value.event_id !== 'string' || !/^[a-z0-9][a-z0-9-]{0,62}$/.test(value.event_id) ||
      typeof value.relay !== 'string' || !Number.isSafeInteger(value.expires_at) || value.expires_at <= now()) {
    throw new Error('Use a current Local Event enrollment QR.');
  }
  const relay = `wss://${window.location.host}/relay`;
  if (window.location.protocol !== 'https:' || value.relay !== relay) {
    throw new Error('Open this page at the HTTPS address on the event QR.');
  }
  return { event_id: value.event_id, expires_at: value.expires_at, relay };
}

function keySlot(profile: Enrollment) {
  return `mish-event-key:${profile.event_id}:${profile.expires_at}`;
}

function startSession(profile: Enrollment): Session {
  // Tab-local storage keeps the recipient identity through a refresh or disconnect.
  for (const slot of Object.keys(sessionStorage)) {
    if (slot.startsWith('mish-event-key:') && Number(slot.split(':').at(-1)) <= now()) {
      sessionStorage.removeItem(slot);
    }
  }
  const stored = sessionStorage.getItem(keySlot(profile));
  const key = stored ? hexToBytes(stored) : generateSecretKey();
  sessionStorage.setItem(keySlot(profile), bytesToHex(key));
  return { profile, key };
}

function decodeMessage(id: unknown, event: NostrEvent, session: Session): Message | undefined {
  if (!verifyEvent(event)) return;
  if (id === 'room' && event.kind === 20000 && validText(event.content) &&
      event.tags.some(([tag, value]) => tag === 't' && value === `mish:${session.profile.event_id}`)) {
    return { id: event.id, author: event.pubkey, text: event.content, channel: 'Room' };
  }
  if (id === 'dm' && event.kind === 1059 &&
      event.tags.some(([tag, value]) => tag === 'p' && value === getPublicKey(session.key))) {
    const seal = unwrapGiftWrap(event, session.key);
    if (!verifyEvent(seal)) return;
    const rumor = openSeal(seal, session.key);
    if (rumor.kind !== 14 || rumor.id !== getEventHash(rumor) || !validText(rumor.content)) return;
    return { id: rumor.id, author: rumor.pubkey, text: rumor.content, channel: 'DM' };
  }
}

function LocalEvent() {
  const [preview, setPreview] = useState<Enrollment>();
  const [session, setSession] = useState<Session>();
  const [status, setStatus] = useState('');
  const [accepted, setAccepted] = useState('');
  const [scanning, setScanning] = useState(false);
  const [online, setOnline] = useState(false);
  const [messages, setMessages] = useState<Message[]>([]);
  const [text, setText] = useState('');
  const [recipient, setRecipient] = useState('');
  const socket = useRef<WebSocket>();
  const pending = useRef(new Set<string>());
  const scan = useCallback((raw: string) => {
    try {
      setPreview(readEnrollment(raw));
      setScanning(false);
      setStatus('');
    } catch (error) {
      setStatus(error instanceof SyntaxError ? 'The QR does not contain enrollment JSON.' : (error as Error).message);
    }
  }, []);

  useEffect(() => {
    if (!session) return;
    const { profile, key } = session;
    const pubkey = getPublicKey(key);
    let disposed = false;
    let retry: number | undefined;
    function connect() {
      if (disposed || now() >= profile.expires_at) return;
      const ws = new WebSocket(profile.relay);
      socket.current = ws;
      const send = (data: unknown) => ws.send(JSON.stringify(data));
      let authId: string | undefined;
      ws.onopen = () => {
        setOnline(true);
        setStatus('Connected to the event relay');
        send(['REQ', 'room', { kinds: [20000], '#t': [`mish:${profile.event_id}`], limit: 0 }]);
      };
      ws.onclose = () => {
        if (disposed) return;
        setOnline(false);
        if (pending.current.size) setAccepted('Relay acceptance was not confirmed.');
        pending.current.clear();
        setStatus('Relay connection interrupted. Reconnecting…');
        retry = window.setTimeout(connect, 2000);
      };
      ws.onmessage = ({ data }) => {
        if (disposed || now() >= profile.expires_at || typeof data !== 'string' || data.length > 8192) return;
        try {
          const [type, id, value] = JSON.parse(data);
          if (type === 'AUTH' && typeof id === 'string' && id.length <= 256) {
            const auth = finalizeEvent({ kind: 22242, created_at: now(), content: '',
              tags: [['relay', profile.relay], ['challenge', id]] }, key);
            authId = auth.id;
            send(['AUTH', auth]);
          } else if (type === 'OK' && id === authId) {
            if (value) send(['REQ', 'dm', { kinds: [1059], '#p': [pubkey] }]);
            else setStatus('Connected to the event relay. Private inbox authentication failed.');
          } else if (type === 'OK' && pending.current.delete(id)) {
            setAccepted(value ? 'Accepted by this relay' : 'The relay rejected the message.');
          } else if (type === 'EVENT') {
            const message = decodeMessage(id, value, session);
            if (message) setMessages((received) => received.some(({ id }) => id === message.id)
              ? received : [...received.slice(-199), message]);
          }
        } catch { /* Discard malformed frames, signatures, or ciphertext. */ }
      };
    }
    connect();
    const checkExpiry = window.setInterval(() => {
      if (now() >= profile.expires_at) {
        sessionStorage.removeItem(keySlot(profile));
        setSession(undefined);
        setMessages([]);
        setStatus('The event has ended.');
      }
    }, 1000);
    return () => {
      disposed = true;
      window.clearInterval(checkExpiry);
      window.clearTimeout(retry);
      socket.current?.close();
      socket.current = undefined;
      pending.current.clear();
      setOnline(false);
    };
  }, [session]);

  function publish() {
    const ws = socket.current;
    if (!session || !ws || ws.readyState !== WebSocket.OPEN || now() >= session.profile.expires_at || !validText(text)) return;
    if (pending.current.size >= 16) {
      setAccepted('Waiting for the relay to acknowledge earlier messages.');
      return;
    }
    const { key, profile } = session;
    try {
      const destination = recipient.trim();
      let events: NostrEvent[];
      if (destination) {
        const parsed = destination.startsWith('npub') ? nip19.decode(destination) : undefined;
        const pubkey = parsed?.type === 'npub' ? parsed.data : destination;
        if (!/^[0-9a-f]{64}$/.test(pubkey)) throw new Error('Enter a recipient’s npub or public key.');
        const rumor = createRumor(text, key, [{ publicKey: pubkey }]);
        events = [...new Set([pubkey, getPublicKey(key)])].map((address) =>
          createGiftWrap(createSeal(rumor, key, address), address));
      } else {
        events = [finalizeEvent({ kind: 20000, created_at: now(),
          tags: [['t', `mish:${profile.event_id}`]], content: text }, key)];
      }
      if (events.some((event) => bytes(JSON.stringify(event)) > 4096)) throw new Error('The signed message exceeds the relay limit.');
      pending.current.add(events[0].id);
      for (const event of events) {
        ws.send(JSON.stringify(['EVENT', event]));
      }
      setText('');
      setAccepted('Waiting for relay acceptance…');
    } catch (error) {
      setAccepted((error as Error).message);
    }
  }

  return <main>
    <h1>BitChat Local Event</h1>
    {status && <p role="status">{status}</p>}
    {!session ? <section aria-label="Enrollment">
      {!scanning && <button type="button" onClick={() => setScanning(true)}>Import event QR</button>}
      {scanning && <QRScanner onScan={scan} onClose={() => setScanning(false)} />}
      {preview && <div>
        <p>Join <strong>{preview.event_id}</strong> using <code>{preview.relay}</code> until {new Date(preview.expires_at * 1000).toLocaleString()}.</p>
        <button type="button" onClick={() => {
          if (preview.expires_at <= now()) { setStatus('The event has ended.'); return; }
          setSession(startSession(preview));
          setPreview(undefined);
        }}>Connect to event</button>
      </div>}
    </section> : <>
      <div class="toolbar">
        <h2>{session.profile.event_id}</h2>
        <button type="button" onClick={() => {
          setSession(undefined); setMessages([]); setStatus(''); setAccepted(''); setText(''); setRecipient('');
        }}>Leave event</button>
      </div>
      <label>Your event public key<input readOnly value={nip19.npubEncode(getPublicKey(session.key))} onFocus={(event) => event.currentTarget.select()} /></label>
      <ol aria-label="Event messages" aria-live="polite">
        {messages.map(({ id, author, text, channel }) => <li key={id}>
          <strong title={nip19.npubEncode(author)}>{channel} · {author.slice(0, 10)}</strong>
          <p>{text}</p>
          {channel === 'DM' && author !== getPublicKey(session.key) &&
            <button type="button" onClick={() => setRecipient(nip19.npubEncode(author))}>Reply privately</button>}
        </li>)}
      </ol>
      <form onSubmit={(event) => { event.preventDefault(); publish(); }}>
        <label>DM recipient (leave blank for the room)<input value={recipient} onInput={(event) => setRecipient(event.currentTarget.value)} /></label>
        <label>Message<textarea value={text} onInput={(event) => setText(event.currentTarget.value)} /></label>
        <div class="toolbar"><span>{bytes(text)}/160 bytes</span><button disabled={!online || !validText(text)}>Send</button></div>
        <p role="status">{accepted}</p>
      </form>
    </>}
  </main>;
}

render(<LocalEvent />, document.getElementById('event-app')!);
