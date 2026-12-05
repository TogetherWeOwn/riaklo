<script lang="ts">
  import type { PageProps } from './$types';

  let { data }: PageProps = $props();
</script>

<svelte:head>
  <title>{data.appName}</title>
</svelte:head>

<h1>{data.appName}</h1>
{#if data.pricingEnabled}
  <p><a href="/pricing">View pricing</a></p>
{/if}

<style>
  a {
    color: var(--suite-color-accent);
  }
</style>
