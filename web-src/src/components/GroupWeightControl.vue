<script setup lang="ts">
import UiButton from "./UiButton.vue";
import UiField from "./UiField.vue";
import UiIcon from "./UiIcon.vue";

const props = withDefaults(defineProps<{ modelValue: number; disabled?: boolean }>(), { disabled: false });
const emit = defineEmits<{ "update:modelValue": [value: number] }>();

function adjust(step: number) {
  if (props.disabled) return;
  const value = Math.max(0, Math.min(999, props.modelValue + step));
  if (value !== props.modelValue) emit("update:modelValue", value);
}
</script>

<template>
  <UiField label="权重" help="0–999，数值越小越靠上；相同权重保持原有顺序。">
    <div class="weight-control" role="group" aria-label="群权重">
      <UiButton :disabled="disabled || modelValue <= 0" aria-label="减小权重" @click="adjust(-1)">
        <UiIcon name="minus" :size="16" />
      </UiButton>
      <output class="weight-value" aria-label="当前权重" aria-live="polite" aria-atomic="true">{{ modelValue }}</output>
      <UiButton :disabled="disabled || modelValue >= 999" aria-label="增加权重" @click="adjust(1)">
        <UiIcon name="plus" :size="16" />
      </UiButton>
    </div>
  </UiField>
</template>

<style scoped>
.weight-control { display: flex; align-items: center; gap: 8px; }
.weight-control :deep(.btn) { width: var(--h-ctl); min-width: 40px; padding: 0; }
.weight-value { min-width: 56px; color: var(--ink); font-size: 14px; font-variant-numeric: tabular-nums; text-align: center; }
@media (max-width: 900px), (max-height: 520px) {
  .weight-control :deep(.btn) { width: 44px; }
}
</style>
