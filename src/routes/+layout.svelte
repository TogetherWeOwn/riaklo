<script lang="ts">
  import { page } from '$app/state';
  import Shell, { type SuiteV1 } from '#lib/Shell.svelte';
  import type { LayoutProps } from './$types';

  let { children, data }: LayoutProps = $props();
  const suitePage = $derived(
    page.status === 200 && (page.route.id === '/account/apps' || page.route.id === '/account/plan')
  );
  const launcher = $derived(
    suitePage && page.route.id === '/account/apps'
      ? (page.data.launcher as SuiteV1['launcher'])
      : undefined
  );
</script>

{#snippet legalFooter()}
  <nav aria-label="Legal">
    <a href="/legal/privacy">Privacy Policy</a>
    <a href="/legal/terms">Terms of Service</a>
  </nav>
{/snippet}

{#snippet suiteNavigation()}
  <nav aria-label="Suite">
    <a href="/account/apps" aria-current={page.route.id === '/account/apps' ? 'page' : undefined}>Apps</a>
    <a href="/account/plan" aria-current={page.route.id === '/account/plan' ? 'page' : undefined}>Your plan</a>
    <a href="/">Account</a>
  </nav>
{/snippet}

<Shell
  appName={data.appName}
  navigation={suitePage ? suiteNavigation : undefined}
  footer={data.memberSessionsPage || suitePage ? undefined : legalFooter}
  launcherV1={launcher}
>
  {@render children()}
</Shell>

<style>
  nav {
    display: flex;
    flex-wrap: wrap;
    gap: var(--suite-space-2);
  }

  a {
    color: var(--suite-color-accent);
    display: inline-flex;
    align-items: center;
    min-block-size: 1.5rem;
  }

  a[aria-current="page"] {
    font-weight: 700;
  }
</style>

<!-- preview smoke -->
