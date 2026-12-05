<script module lang="ts">
  export type SuiteApp = 'drive' | 'docs' | 'sheets';
  type EntitledApp = SuiteApp | 'mail';
  export type SuitePlan = EntitledApp | 'bundle';

  export interface SuiteLink {
    app: SuiteApp;
    href: string;
  }

  export interface SuiteV1 {
    entitlements: {
      account_id: string;
      active_plans: SuitePlan[];
      bundle_active: boolean;
      apps: EntitledApp[];
      included_storage_bytes: number;
      export_apps: EntitledApp[];
      access?: 'full' | 'read_only' | 'suspended';
      dunning?: {
        code: 'payment_failed_retrying' | 'payment_failed_read_only' | 'payment_failed_lapsed';
        phase: 'retrying' | 'read_only' | 'lapsed';
        access: 'full' | 'read_only' | 'suspended';
        exports_kept: boolean;
        first_failed_at: number;
        next_retry_at: number | null;
        read_only_at: number;
        lapses_at: number;
        request_id: string;
      };
    };
    launcher: SuiteLink[];
    exports: SuiteLink[];
    storage: {
      period_start: number;
      period_end: number;
      included_storage_bytes: number;
      storage_limit_bytes: number;
      retained_bytes: number | null;
      extra_storage_gb: number | null;
      accepted_at: number | null;
      projected_charge_cents: number | null;
      suspended: boolean;
      monthly_spend_cap_cents: number | null;
      cap_notice_percent: 80 | 100 | null;
      uploads_paused: boolean | null;
      can_quote: boolean;
    } | null;
  }

  export const suitePlanNames: Record<SuitePlan, string> = {
    drive: 'Drive',
    docs: 'Docs',
    sheets: 'Sheets',
    mail: 'Mail',
    bundle: 'Suite bundle'
  };

</script>

<script lang="ts">
  import type { Snippet } from 'svelte';
  import './tokens.css';

  let {
    appName,
    home = '/',
    navigation,
    footer,
    launcherV1,
    children
  }: {
    appName: string;
    home?: string;
    navigation?: Snippet;
    footer?: Snippet;
    launcherV1?: SuiteV1['launcher'];
    children: Snippet;
  } = $props();
</script>

{#snippet suiteLauncherV1(links: SuiteV1['launcher'])}
  {#if links.length}
    <nav class="launcher" aria-label="Available apps">
      <ul>
        {#each links as { app, href } (app)}
          <li><a {href}>{suitePlanNames[app]}</a></li>
        {/each}
      </ul>
    </nav>
  {:else}
    <p>No apps are available on your current plan.</p>
  {/if}
{/snippet}

<div class="shell" class:with-footer={footer}>
  <a class="skip" href="#main-content">Skip to content</a>
  <header>
    <div class="container header-content">
      <a class="brand" href={home}>{appName}</a>
      {@render navigation?.()}
    </div>
  </header>

  <main class="container" id="main-content" tabindex="-1">
    {@render children()}
    {#if launcherV1}
      {@render suiteLauncherV1(launcherV1)}
    {/if}
  </main>
  {#if footer}
    <footer>
      <div class="container">{@render footer()}</div>
    </footer>
  {/if}
</div>

<style>
  :global(body) {
    margin: 0;
  }

  .shell {
    min-block-size: 100dvh;
    background: var(--suite-color-background);
    color: var(--suite-color-text);
    font-family: var(--suite-font-body);
    line-height: 1.55;
    overflow-wrap: anywhere;
  }

  .shell :global(:focus-visible) {
    outline: 3px solid var(--suite-color-accent);
    outline-offset: 3px;
  }

  .with-footer {
    display: flex;
    flex-direction: column;
  }

  header {
    border-block-end: 1px solid var(--suite-color-border);
    background: var(--suite-color-surface);
  }

  .container {
    max-inline-size: var(--suite-content-width);
    margin-inline: auto;
    padding-inline: var(--suite-space-3);
  }

  .header-content {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--suite-space-2);
    padding-block: var(--suite-space-2);
  }

  .brand {
    display: inline-flex;
    align-items: center;
    min-block-size: 1.5rem;
    color: inherit;
    font-weight: 700;
    text-decoration: none;
  }

  main {
    padding-block: var(--suite-space-4);
  }

  .with-footer main {
    inline-size: calc(100% - 2 * var(--suite-space-3));
  }

  footer {
    margin-block-start: auto;
    padding-block: var(--suite-space-2);
    border-block-start: 1px solid var(--suite-color-border);
    background: var(--suite-color-surface);
  }

  .skip {
    position: absolute;
    inset-block-start: var(--suite-space-1);
    inset-inline-start: var(--suite-space-1);
    z-index: 1;
    padding: var(--suite-space-1) var(--suite-space-2);
    background: var(--suite-color-surface);
    color: var(--suite-color-accent);
  }

  .skip:not(:focus) {
    clip-path: inset(50%);
  }

  .launcher ul {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 12rem), 1fr));
    gap: var(--suite-space-2);
    margin-block: 0;
    padding: 0;
    list-style: none;
  }

  .launcher a {
    display: block;
    padding: var(--suite-space-3);
    border: 1px solid var(--suite-color-border);
    border-radius: var(--suite-radius);
    background: var(--suite-color-surface);
    color: var(--suite-color-accent);
    font-weight: 600;
  }
</style>
