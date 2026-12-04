<script lang="ts">
  import type { PageProps } from './$types';

  let { data }: PageProps = $props();
</script>

<svelte:head>
  <title>{data.appName}</title>
</svelte:head>

<h1>{data.appName}</h1>
