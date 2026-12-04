<script lang="ts">
  import Shell from '$lib/Shell.svelte';
  import type { LayoutProps } from './$types';

  let { children, data }: LayoutProps = $props();
</script>

<Shell appName={data.appName}>
  {#snippet footer()}
    <nav aria-label="Legal">
      <a href="/legal/privacy">Privacy Policy</a>
      <a href="/legal/terms">Terms of Service</a>
    </nav>
  {/snippet}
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
