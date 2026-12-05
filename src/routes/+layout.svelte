<script lang="ts">
  import Shell from '#lib/Shell.svelte';
  import type { LayoutProps } from './$types';

  let { children, data }: LayoutProps = $props();
</script>

{#snippet legalFooter()}
  <nav aria-label="Legal">
    <a href="/legal/privacy">Privacy Policy</a>
    <a href="/legal/terms">Terms of Service</a>
  </nav>
{/snippet}

<Shell appName={data.appName} footer={data.memberSessionsPage ? undefined : legalFooter}>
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
