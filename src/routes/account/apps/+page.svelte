<script lang="ts">
  import type { PageProps } from './$types';

  let { data }: PageProps = $props();
</script>

<svelte:head>
  <title>Apps · {data.appName}</title>
</svelte:head>

<h1>Apps</h1>
