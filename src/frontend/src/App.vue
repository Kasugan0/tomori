<script setup lang="ts">
import arcoZhCn from '@arco-design/web-vue/es/locale/lang/zh-cn'
</script>

<template>
  <a-config-provider :locale="arcoZhCn" size="medium" global>
    <router-view />
  </a-config-provider>
</template>
