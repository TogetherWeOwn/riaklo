<script lang="ts">
  import { suitePlanNames } from '#lib/Shell.svelte';
  import type { PageProps } from './$types';

  let { data }: PageProps = $props();
  const number = new Intl.NumberFormat('en-US', { maximumFractionDigits: 3 });
  const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
  const rate = new Intl.NumberFormat('en-US', {
    style: 'currency', currency: 'USD', maximumFractionDigits: 6
  });
  const monthEnd = new Intl.DateTimeFormat('en-US', { dateStyle: 'long', timeZone: 'UTC' });

  function storageSize(bytes: number) {
    if (bytes > 0 && bytes < 1_000_000) return `${number.format(bytes)} bytes`;
    return `${number.format(bytes / 1_000_000_000)} GB`;
  }

  const storage = $derived(data.suite.storage);
  const plans = $derived(data.suite.entitlements.active_plans);
  const quote = $derived(data.storage_quote);
  const dunning = $derived(data.suite.entitlements.dunning);
</script>

<svelte:head>
  <title>Your plan · {data.appName}</title>
</svelte:head>

<h1>Your plan</h1>
{#if dunning}
  <section aria-labelledby="payment-notice-heading">
    <h2 id="payment-notice-heading">Your last payment did not go through</h2>
    {#if dunning.phase === 'retrying'}
      <p>
        We will try your payment method again{dunning.next_retry_at
          ? ` on ${monthEnd.format(dunning.next_retry_at * 1_000)}`
          : ''}. Update your payment method before {monthEnd.format(dunning.read_only_at * 1_000)}
        to keep full access.
      </p>
    {:else if dunning.phase === 'read_only'}
      <p>
        Your files are read-only. You can still open, download and export them.
        Update your payment method to restore uploads and edits before
        {monthEnd.format(dunning.lapses_at * 1_000)}.
      </p>
    {:else}
      <p>Paid access has ended. You can still export your files.</p>
    {/if}
    <p>Support reference: <code>{dunning.request_id}</code></p>
  </section>
{/if}
<dl>
  <div>
    <dt>Current plan</dt>
    <dd>{plans.length ? plans.map((plan) => suitePlanNames[plan]).join(', ') : 'No paid plan'}</dd>
  </div>
  <div>
    <dt id="storage-used">Storage used</dt>
    <dd>
      {storage?.retained_bytes != null ? storageSize(storage.retained_bytes) : 'Usage unavailable'}
      {#if storage?.retained_bytes != null && storage.storage_limit_bytes > 0}
        <meter
          aria-labelledby="storage-used"
          value={Math.min(storage.retained_bytes, storage.storage_limit_bytes)}
          max={storage.storage_limit_bytes}
        ></meter>
        <small>of {storageSize(storage.storage_limit_bytes)} total capacity</small>
      {/if}
    </dd>
  </div>
  <div>
    <dt>Included storage</dt>
    <dd>{storageSize(data.suite.entitlements.included_storage_bytes)}</dd>
  </div>
  <div>
    <dt>Projected pay-as-you-go overage this month</dt>
    <dd>
      {#if !storage}
        Projection unavailable
      {:else if storage.suspended}
        Paused after a plan change
      {:else if storage.extra_storage_gb === null}
        Off
      {:else if storage.projected_charge_cents === null}
        Projection unavailable
      {:else}
        {usd.format(storage.projected_charge_cents / 100)}
      {/if}
    </dd>
  </div>
</dl>

{#if !plans.length && data.suite.exports.length && !data.closing}
  <p>
    <strong>Your plan has ended.</strong>
    Your files are kept. You can still open, download and export them below, and new uploads are paused until you subscribe again.
  </p>
{/if}

{#if storage?.uploads_paused && storage.retained_bytes != null}
  <p>
    <strong>{storage.cap_notice_percent === 100 ? '100% of your storage spend cap reached.' : 'Storage limit reached.'}</strong>
    New uploads are paused. You can still open, download and export your files.
  </p>
{:else if storage?.cap_notice_percent === 80}
  <p><strong>80% of your storage spend cap reached.</strong> New uploads pause when you reach the cap.</p>
{/if}

{#if storage?.monthly_spend_cap_cents != null}
  <p>
    Monthly storage spend cap <strong>{usd.format(storage.monthly_spend_cap_cents / 100)}</strong>.
    Cap notices use the full-month rate for the storage you hold. The projected charge accounts for time used.
  </p>
{/if}

{#if quote}
  <section aria-labelledby="storage-quote-heading">
    <h2 id="storage-quote-heading">Review metered storage</h2>
    <dl>
      <div><dt>Storage used</dt><dd>{storageSize(quote.retained_bytes)}</dd></div>
      <div><dt>Included allowance</dt><dd>{storageSize(quote.included_storage_bytes)}</dd></div>
      <div><dt>Extra storage cap</dt><dd>{number.format(quote.extra_storage_gb)} GB</dd></div>
      <div><dt>Price per GB-month</dt><dd>{rate.format(quote.rate_microusd_per_gb_month / 1_000_000)}</dd></div>
      <div><dt>Projected overage charge</dt><dd>{usd.format(quote.projected_charge_cents / 100)}</dd></div>
      <div><dt>Monthly storage spend cap</dt><dd>{usd.format(quote.monthly_spend_cap_cents / 100)}</dd></div>
    </dl>
    <p>
      The estimate assumes your current usage through the end of the billing month.
      Charges depend on how much extra storage you use and for how long.
      This authorization runs until 00:00 UTC on {monthEnd.format(quote.period_end * 1_000)}.
    </p>
    <form method="post" action="/account/plan" aria-labelledby="storage-quote-heading">
      <input type="hidden" name="csrf_token" value={data.csrf_token} />
      <input type="hidden" name="action" value="activate" />
      <input type="hidden" name="quote_id" value={quote.quote_id} />
      <button type="submit">Confirm and turn on metered storage</button>
      <a href="/account/plan">Change cap</a>
    </form>
  </section>
{:else if storage?.can_quote}
  <section aria-labelledby="metered-storage-heading">
    <h2 id="metered-storage-heading">Add metered storage</h2>
    <form method="post" action="/account/plan" aria-labelledby="metered-storage-heading">
      <input type="hidden" name="csrf_token" value={data.csrf_token} />
      <input type="hidden" name="action" value="quote" />
      <div class="cap-field">
        <label for="extra-storage-gb">Extra storage cap in GB</label>
        <input id="extra-storage-gb" name="extra_storage_gb" type="number" min="1" max="10000" step="1" required />
      </div>
      <button type="submit">Review estimated charge</button>
    </form>
  </section>
{/if}

{#if data.plans.length}
  <section aria-labelledby="manage-heading">
    <h2 id="manage-heading">Manage subscriptions</h2>
    <p>
      Continue to Stripe to change or cancel your subscription. After you cancel, you keep access to your files
      and can export them on this page.
    </p>
    {#each data.plans as { checkout, plan } (checkout)}
      <form method="post" action="/account/plan/manage">
        <input type="hidden" name="csrf_token" value={data.csrf_token} />
        <input type="hidden" name="checkout" value={checkout} />
        <button type="submit">Cancel or change {suitePlanNames[plan]}</button>
      </form>
    {/each}
  </section>
{/if}

{#if data.suite.exports.length}
  <section aria-labelledby="export-heading">
    <h2 id="export-heading">Export your files</h2>
    <ul>
      {#each data.suite.exports as { app, href } (app)}
        <li><a {href}>Export from {suitePlanNames[app]}</a></li>
      {/each}
    </ul>
  </section>
{/if}

{#if data.closing}
  <section aria-labelledby="close-heading">
    <h2 id="close-heading">Your account is closing</h2>
    <p>Nothing renews or charges while your account is closing. You can still open, download and export your files until your deadline.</p>
    <p><a href="/account/close">See your export deadline</a></p>
  </section>
{:else if data.close_account}
  <section aria-labelledby="close-heading">
    <h2 id="close-heading">Close your account</h2>
    <p>Closing is permanent. You get 30 days to export your files first.</p>
    <p><a href="/account/close">Close your account</a></p>
  </section>
{/if}

<style>
  dl {
    display: grid;
    gap: var(--suite-space-2);
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 13rem), 1fr));
  }

  dl div {
    padding: var(--suite-space-2);
    border: 1px solid var(--suite-color-border);
    border-radius: var(--suite-radius);
    background: var(--suite-color-surface);
  }

  dd {
    margin: 0;
    font-weight: 600;
  }

  meter {
    display: block;
    inline-size: 100%;
    margin-block-start: 0.25rem;
  }

  .cap-field {
    display: grid;
    gap: 0.25rem;
    justify-items: start;
    margin-block-end: 0.5rem;
  }

  input[type='number'] {
    box-sizing: border-box;
    inline-size: 8rem;
    min-block-size: 3rem;
    padding-inline: var(--suite-space-2);
    border: 1px solid var(--suite-color-control-border);
    border-radius: 0.375rem;
    background: var(--suite-color-surface);
    color: var(--suite-color-text);
    font: inherit;
    font-size: max(1rem, 1em);
  }

  section {
    margin-block-start: var(--suite-space-4);
  }

  form {
    margin-block: var(--suite-space-2);
  }

  button {
    min-block-size: 3rem;
    padding-inline: var(--suite-space-2);
    border: 1px solid var(--suite-color-control-border);
    border-radius: 0.375rem;
    background: var(--suite-color-surface);
    color: var(--suite-color-text);
    font: inherit;
    cursor: pointer;
  }

  a {
    color: var(--suite-color-accent);
  }
</style>
