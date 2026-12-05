// Run against a clean Local Event gateway using Playwright and Chromium.
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

const [origin, eventId, expiresAt] = process.argv.slice(2);
const relay = new URL('/relay', origin);
assert.equal(relay.protocol, 'https:');
relay.protocol = 'wss:';
const enrollment = JSON.stringify({
  type: 'mish.local-event', version: 1, event_id: eventId,
  relay: relay.href, expires_at: Number(expiresAt),
});

async function enroll(page) {
  await page.getByRole('button', { name: 'Import event QR' }).click();
  await page.getByPlaceholder('Paste QR data here...').fill(enrollment);
  await page.getByRole('button', { name: 'Submit' }).click();
  await page.getByRole('button', { name: 'Connect to event' }).click();
  await page.getByText('Connected to the event relay', { exact: true }).waitFor();
}

async function send(page, text, recipient = '') {
  await page.getByLabel('DM recipient').fill(recipient);
  await page.getByLabel('Message', { exact: true }).fill(text);
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await page.getByText('Accepted by this relay', { exact: true }).waitFor();
}

async function main() {
  const launch = {};
  if (process.env.MISH_BROWSER_PATH) launch.executablePath = process.env.MISH_BROWSER_PATH;
  const fingerprint = process.env.MISH_TEST_CERT_SPKI;
  if (fingerprint) launch.args = [`--ignore-certificate-errors-spki-list=${fingerprint}`];

  const browser = await chromium.launch(launch);
  try {
    const external = [];
    const pages = [];
    for (let client = 0; client < 3; client += 1) {
      const context = await browser.newContext();
      await context.route('**/*', (route) => {
        const url = route.request().url();
        if (new URL(url).origin === new URL(origin).origin) return route.continue();
        external.push(url);
        return route.abort();
      });
      const page = await context.newPage();
      page.on('websocket', (connection) => {
        if (connection.url() !== relay.href) external.push(connection.url());
      });
      await page.goto(origin);
      await enroll(page);
      pages.push(page);
    }
    const [alice, bob, carol] = pages;
    const room = '🧭'.repeat(40);
    await send(alice, room);
    await bob.getByText(room, { exact: true }).waitFor();
    await carol.getByText(room, { exact: true }).waitFor();
    const bobKey = await bob.getByLabel('Your event public key').inputValue();
    await bob.getByRole('button', { name: 'Leave event' }).click();
    await send(alice, 'Private while offline', bobKey);
    await enroll(bob);
    await bob.getByText('Private while offline', { exact: true }).waitFor();
    assert.equal(await bob.getByText(room, { exact: true }).count(), 0);
    assert.equal(await carol.getByText('Private while offline', { exact: true }).count(), 0);
    assert.deepEqual(external, []);
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
