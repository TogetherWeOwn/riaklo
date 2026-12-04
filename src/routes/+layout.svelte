<script lang="ts">
  import Shell from '$lib/Shell.svelte';
  import type { LayoutProps } from './$types';

  let { children, data }: LayoutProps = $props();
</script>

<Shell appName={data.appName}>
  {@render children()}
</Shell>
