<script lang="ts">
  import type { PageProps } from './$types';

  let { data }: PageProps = $props();
  const pricing = $derived(data.pricing);
</script>

<svelte:head>
  <title>Pricing · {data.appName}</title>
  <meta name="description" content="Compare plans and storage for {data.appName}." />
</svelte:head>

<div class="pricing">
  <section class="intro" aria-labelledby="pricing-title">
    <h1 id="pricing-title">Plans &amp; pricing</h1>
    {#if pricing}
      <p>Choose the suite or pay for the apps you use. Each account has one shared storage allowance.</p>
      <p class="preview">Pricing preview · All prices are placeholders in USD.</p>
    {/if}
    {#if data.signupUrl}
      <a class="signup" href={data.signupUrl}>Sign up for {data.appName}</a>
    {:else}
      <p>Account sign-up opens when the beta launches.</p>
    {/if}
  </section>

  {#if pricing}
    <div class="featured">
      <section class="plan bundle">
        <h2>Suite bundle</h2>
        <p class="price"><strong>{pricing.bundle.price}</strong> / month</p>
        <p class="allowance">{pricing.bundle.storage} shared storage</p>
        {#if pricing.bundle.launchedApps.length}
          <p>Included at launch: {pricing.bundle.launchedApps.join(', ')}</p>
        {/if}
        {#if pricing.bundle.upcomingApps.length}
          <p>Coming later: {pricing.bundle.upcomingApps.join(', ')}</p>
        {/if}
      </section>
      <section class="plan">
        <h2>Drive standalone</h2>
        <p class="price"><strong>{pricing.drive.price}</strong> / month</p>
        <p class="allowance">{pricing.drive.storage} included storage</p>
        <p>{pricing.drive.launched ? 'Drive only.' : 'Drive is coming later.'}</p>
      </section>
    </div>

    <section aria-labelledby="compare-plans">
      <h2 id="compare-plans">Compare plans</h2>
      <p>Pick an individual app à la carte or get the suite bundle.</p>
      <!-- svelte-ignore a11y_no_noninteractive_tabindex (the table can overflow on narrow screens) -->
      <div class="table-scroll" role="region" aria-labelledby="compare-plans" tabindex="0">
        <table>
          <caption>Monthly plan prices are placeholders in USD.</caption>
          <thead>
            <tr>
              <th scope="col">Plan</th>
              <th scope="col">Monthly price</th>
              <th scope="col">Storage</th>
              <th scope="col">App access</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <th scope="row">Suite bundle</th>
              <td>{pricing.bundle.price}</td>
              <td>{pricing.bundle.storage}</td>
              <td>
                {#if pricing.bundle.launchedApps.length}
                  <span>{pricing.bundle.launchedApps.join(', ')}</span>
                {/if}
                {#if pricing.bundle.upcomingApps.length}
                  <span class="muted">Later: {pricing.bundle.upcomingApps.join(', ')}</span>
                {/if}
                {#if !pricing.bundle.launchedApps.length && !pricing.bundle.upcomingApps.length}
                  <span>Unavailable</span>
                {/if}
              </td>
            </tr>
            {#each [pricing.drive, ...pricing.otherApps] as plan (plan.name)}
              <tr>
                <th scope="row">{plan.name} standalone</th>
                <td>{plan.price}</td>
                <td>{plan.storage}</td>
                <td>{plan.launched ? plan.name : 'Coming later'}</td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    </section>

    <section class="storage" aria-labelledby="extra-storage">
      <div>
        <h2 id="extra-storage">Pay-as-you-go storage</h2>
        <p>Opt in and set a cap on extra storage. We bill monthly for how much storage you use above your shared allowance and how long you use it.</p>
      </div>
      <div>
        <p class="price"><strong>{pricing.storageRate}</strong> / GB-month</p>
        <p class="muted">Placeholder rate · USD</p>
      </div>
    </section>

    <section class="faq" aria-labelledby="faq-title">
      <h2 id="faq-title">Frequently asked questions</h2>
      <details>
        <summary>How does shared storage work?</summary>
        <p>All enabled apps use the same storage pool. A standalone plan adds storage if the bundle doesn't already cover that app. Your included allowance is applied once to your account's total usage.</p>
      </details>
      <details>
        <summary>What happens when I reach my storage limit?</summary>
        <p>Without opting in, new uploads stop at your included allowance. If you opt in to extra storage, new uploads stop when you reach the cap you set above that allowance.</p>
      </details>
      <details>
        <summary>Can I export my files after I cancel?</summary>
        <p>Yes. Cancelling or downgrading a plan preserves export access for the apps you previously had, even when paid features end.</p>
      </details>
    </section>
  {:else}
    <section class="plan" aria-labelledby="free-beta">
      <h2 id="free-beta">Free beta</h2>
      <p class="price"><strong>$0</strong> / month</p>
      <p>Available apps share your account’s included storage.</p>
    </section>
  {/if}
</div>

<style>
  .pricing {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: clamp(2.25rem, 6vw, 4.5rem);
    padding-block: clamp(1rem, 5vw, 4rem);
  }

  h1, h2, p {
    margin: 0;
  }

  h1, h2 {
    line-height: 1.15;
    letter-spacing: -0.035em;
  }

  h1 {
    font-size: clamp(2.5rem, 8vw, 5rem);
  }

  h2 {
    font-size: clamp(1.375rem, 3vw, 2rem);
  }

  p {
    margin-block-start: var(--suite-space-1);
    max-inline-size: 58ch;
  }

  .intro {
    text-align: center;
  }

  .intro p {
    margin-inline: auto;
  }

  .intro p:first-of-type {
    margin-block-start: var(--suite-space-2);
    font-size: 1.125rem;
  }

  .preview, .muted, caption {
    color: var(--suite-color-muted);
    font-size: 0.875rem;
  }

  .signup {
    display: inline-block;
    margin-block-start: var(--suite-space-3);
    padding: 0.75rem 1.25rem;
    border-radius: var(--suite-radius);
    background: var(--suite-color-accent);
    color: var(--suite-color-surface);
    font-weight: 700;
    text-underline-offset: 0.2em;
  }

  .featured {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 22rem), 1fr));
    gap: var(--suite-space-2);
  }

  .plan, .storage {
    padding: clamp(1.125rem, 4vw, 2rem);
    border: 1px solid var(--suite-color-border);
    border-radius: var(--suite-radius);
    background: var(--suite-color-surface);
  }

  .bundle {
    border-color: var(--suite-color-accent);
    background: color-mix(in srgb, var(--suite-color-accent) 7%, var(--suite-color-surface));
  }

  .price {
    margin-block-start: var(--suite-space-2);
    color: var(--suite-color-muted);
    line-height: 1.2;
  }

  .price strong {
    color: var(--suite-color-text);
    font-size: clamp(2rem, 6vw, 3.25rem);
    letter-spacing: -0.045em;
    font-variant-numeric: tabular-nums;
    overflow-wrap: anywhere;
  }

  .allowance {
    font-weight: 700;
  }

  .table-scroll {
    margin-block-start: var(--suite-space-2);
    overflow-x: auto;
    border: 1px solid var(--suite-color-border);
    border-radius: var(--suite-radius);
    background: var(--suite-color-surface);
  }

  table {
    border-collapse: collapse;
    inline-size: 100%;
    min-inline-size: 24rem;
    text-align: start;
  }

  caption {
    padding: var(--suite-space-1) var(--suite-space-2);
    text-align: start;
  }

  th, td {
    padding: 0.75rem clamp(0.625rem, 2.5vw, 1.25rem);
    border-block-start: 1px solid var(--suite-color-border);
    text-align: start;
    vertical-align: top;
  }

  thead {
    background: var(--suite-color-background);
  }

  td span {
    display: block;
  }

  .storage {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--suite-space-2) var(--suite-space-4);
  }

  .storage .price {
    margin-block-start: 0;
  }

  .faq h2 {
    margin-block-end: var(--suite-space-2);
  }

  details {
    border-block-start: 1px solid var(--suite-color-border);
  }

  details:last-child {
    border-block-end: 1px solid var(--suite-color-border);
  }

  details p {
    margin-block: 0 var(--suite-space-2);
  }

  summary {
    padding-block: var(--suite-space-2);
    font-weight: 700;
    cursor: pointer;
  }

</style>
