const appNames = {
  drive: 'Drive',
  docs: 'Docs',
  sheets: 'Sheets',
  mail: 'Mail'
} as const;

const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const storageRate = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  maximumFractionDigits: 6
});
const gb = new Intl.NumberFormat('en-US', { style: 'unit', unit: 'gigabyte' });
type AppName = keyof typeof appNames;

function record(value: unknown): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new Error('Expected a billing catalog object');
  }
  return value as Record<string, unknown>;
}

function amount(value: unknown): number {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0) {
    throw new Error('Expected a non-negative billing catalog integer');
  }
  return value;
}

function appList(value: unknown) {
  if (!Array.isArray(value)) throw new Error('Expected a list of billing apps');
  return new Set(value.map((app: unknown) => {
    if (typeof app !== 'string' || !Object.hasOwn(appNames, app)) {
      throw new Error('Unknown billing app');
    }
    return app as AppName;
  }));
}

function decimal(value: unknown, digits: number): `${number}` {
  const units = BigInt(amount(value));
  const scale = 10n ** BigInt(digits);
  return `${units / scale}.${String(units % scale).padStart(digits, '0')}` as `${number}`;
}

function offer(value: unknown) {
  const { monthly_cents, storage_gb } = record(value);
  return {
    price: usd.format(decimal(monthly_cents, 2)),
    storage: gb.format(amount(storage_gb))
  };
}

export function pricingCatalog(json?: string, paidBilling?: string) {
  if (paidBilling !== 'true') return null;
  if (!json) throw new Error('Missing billing catalog');
  const catalog = record(JSON.parse(json));
  const launched = appList(catalog.launched_apps);
  const bundle = record(catalog.bundle);
  const bundleApps = appList(bundle.apps);
  const standalone = record(catalog.standalone);
  const [drive, ...otherApps] = (Object.keys(appNames) as AppName[]).map((id) => ({
    name: appNames[id],
    ...offer(standalone[id]),
    launched: launched.has(id)
  }));
  const bundled = [...bundleApps].map((id) => ({
    name: appNames[id],
    launched: launched.has(id)
  }));

  return {
    bundle: {
      ...offer(bundle.offer),
      launchedApps: bundled.filter((app) => app.launched).map((app) => app.name),
      upcomingApps: bundled.filter((app) => !app.launched).map((app) => app.name)
    },
    drive,
    otherApps,
    storageRate: storageRate.format(decimal(catalog.payg_microusd_per_gb_month, 6))
  };
}
