<script lang="ts">
  import { page } from '$app/state';
  import Shell from '$lib/Shell.svelte';
  import type { LayoutProps } from './$types';

  let { children, data }: LayoutProps = $props();
  const suitePage = $derived(
    page.status === 200 && (page.route.id === '/account/apps' || page.route.id === '/account/plan')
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
    <a href="/account/apps">Apps</a>
    <a href="/account/plan">Your plan</a>
    <a href="/">Account</a>
  </nav>
{/snippet}

<Shell
  appName={data.appName}
  navigation={suitePage ? suiteNavigation : undefined}
  footer={data.memberSessionsPage || suitePage ? undefined : legalFooter}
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
  }
</style>
