import { Resolver } from 'node:dns/promises';
import { readFileSync, realpathSync } from 'node:fs';

const dnsName = /^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/i;

function hasSpf(records) {
  const policies = records.map((chunks) => chunks.join('')).filter((txt) => /^v=spf1(?: |$)/i.test(txt));
  return policies.length === 1 && /^v=spf1 +\S/i.test(policies[0]);
}

function hasDmarc(records) {
  const policies = records.map((chunks) => chunks.join(''))
    .filter((txt) => /^[vV][ \t]*=[ \t]*DMARC1[ \t]*(?:;|$)/.test(txt));
  if (policies.length !== 1) return false;
  const requests = policies[0].split(';').map((tag) => tag.trim()).filter((tag) => /^p[ \t]*=/i.test(tag));
  return requests.length === 1 && /^p[ \t]*=[ \t]*(none|quarantine|reject)$/i.test(requests[0]);
}

export async function checkSupportDns(supportEmail, resolver = new Resolver({ timeout: 3000, tries: 2 })) {
  const domain = typeof supportEmail === 'string'
    ? supportEmail.trim().match(/^[^@\s]+@([^@\s]+)$/)?.[1]?.toLowerCase()
    : undefined;
  if (!domain || !dnsName.test(domain)) throw new Error('Set SUPPORT_EMAIL to an address with a valid mail domain.');

  const apex = `${domain}.`;
  const dmarc = `_dmarc.${apex}`;
  const [mx, spf, policy] = await Promise.allSettled([
    resolver.resolveMx(apex),
    resolver.resolveTxt(apex),
    resolver.resolveTxt(dmarc)
  ]);
  const checks = [
    [mx, `MX ${apex}`, 'publish MX records with real mail hosts',
      (records) => records.length > 0 && records.every(({ exchange }) => dnsName.test(exchange.replace(/\.$/, '')))],
    [spf, `SPF TXT ${apex}`, 'publish one v=spf1 record with the authorized sender policy', hasSpf],
    [policy, `DMARC TXT ${dmarc}`, 'publish one v=DMARC1 record with p=none, quarantine or reject', hasDmarc]
  ];
  const failures = [];
  for (const [result, record, fix, valid] of checks) {
    if (result.status === 'fulfilled') {
      if (!valid(result.value)) failures.push(`${record}: ${fix}.`);
    } else if (['ENODATA', 'ENOTFOUND'].includes(result.reason.code)) {
      failures.push(`${record}: ${fix}.`);
    } else {
      failures.push(`${record}: DNS lookup failed (${result.reason.code ?? result.reason.message}).`);
    }
  }
  if (failures.length) throw new Error(`Support mail DNS preflight failed:\n${failures.join('\n')}`);
  return domain;
}

const isMain = import.meta.main ?? (process.argv[1] && realpathSync(process.argv[1]) === import.meta.filename);
if (isMain) {
  const config = new URL('../src/lib/server/legal/config.json', import.meta.url);
  try {
    const { SUPPORT_EMAIL } = JSON.parse(readFileSync(config, 'utf8'));
    const domain = await checkSupportDns(SUPPORT_EMAIL);
    console.log(`Support mail DNS preflight passed for ${domain} (MX, SPF, DMARC).`);
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
