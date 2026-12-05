<script lang="ts">
  import { suitePlanNames } from '#lib/Shell.svelte';
  import type { PageProps } from './$types';

  let { data }: PageProps = $props();
  const number = new Intl.NumberFormat('en-US', { maximumFractionDigits: 3 });
  const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });

  function storageSize(bytes: number) {
    if (bytes > 0 && bytes < 1_000_000) return `${number.format(bytes)} bytes`;
    return `${number.format(bytes / 1_000_000_000)} GB`;
  }

  const storage = $derived(data.suite.storage);
  const plans = $derived(data.suite.entitlements.active_plans);
</script>

<svelte:head>
  <title>Your plan · {data.appName}</title>
</svelte:head>

<h1>Your plan</h1>
<dl>
  <div>
    <dt>Current plan</dt>
    <dd>{plans.length ? plans.map((plan) => suitePlanNames[plan]).join(', ') : 'No paid plan'}</dd>
  </div>
  <div>
    <dt>Storage used</dt>
    <dd>{storage?.retained_bytes != null ? storageSize(storage.retained_bytes) : 'Usage unavailable'}</dd>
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

{#if data.plans.length}
  <section aria-labelledby="manage-heading">
    <h2 id="manage-heading">Manage subscriptions</h2>
    <p>Continue to Stripe to review available plan changes or cancel your subscription.</p>
    {#each data.plans as { checkout, plan } (checkout)}
      <form method="post" action="/account/plan/manage">
        <input type="hidden" name="csrf_token" value={data.csrf_token} />
        <input type="hidden" name="checkout" value={checkout} />
        <button type="submit">Manage {suitePlanNames[plan]}</button>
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
