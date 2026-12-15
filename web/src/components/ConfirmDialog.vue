<script setup lang="ts">
// Dialog: asks one question before something that can't be undone, says what stops and
// what stays, and repeats the verb on its danger button. Reka UI's AlertDialog gives
// role="alertdialog", the focus trap, focus on Cancel at opening (so Enter never confirms
// by accident) and focus back to the opener. The parent keeps it open while the request
// runs and passes any error, shown under the body.
import {
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogOverlay,
  AlertDialogPortal,
  AlertDialogRoot,
  AlertDialogTitle,
} from 'reka-ui'
import { useI18n } from 'vue-i18n'

import AppNotice from './AppNotice.vue'

const open = defineModel<boolean>('open', { required: true })
const props = defineProps<{
  title: string
  description: string
  confirmLabel: string
  busyLabel: string
  busy: boolean
  error?: { title: string; body: string } | null
}>()
const emit = defineEmits<{ confirm: []; closeAutoFocus: [event: Event] }>()
const { t } = useI18n()

function cancel(event: Event): void {
  // While the request runs, Cancel is unavailable (aria-disabled), not hidden.
  if (props.busy) event.preventDefault()
}
</script>

<template>
  <AlertDialogRoot v-model:open="open">
    <AlertDialogPortal>
      <AlertDialogOverlay class="dialog-overlay" />
      <AlertDialogContent
        class="dialog"
        data-testid="confirm-dialog"
        @escape-key-down="busy && $event.preventDefault()"
        @close-auto-focus="emit('closeAutoFocus', $event)"
      >
        <AlertDialogTitle class="type-title-2">{{ title }}</AlertDialogTitle>
        <AlertDialogDescription class="type-body-large secondary">{{ description }}</AlertDialogDescription>
        <AppNotice v-if="error" kind="error" :title="error.title" :body="error.body" />
        <div class="dialog__actions">
          <AlertDialogCancel
            class="button button--quiet"
            :aria-disabled="busy ? 'true' : undefined"
            @click="cancel"
          >
            {{ t('app.cancel') }}
          </AlertDialogCancel>
          <button
            type="button"
            class="button button--danger"
            :aria-busy="busy ? 'true' : undefined"
            @click="!busy && emit('confirm')"
          >
            {{ busy ? busyLabel : confirmLabel }}
          </button>
        </div>
      </AlertDialogContent>
    </AlertDialogPortal>
  </AlertDialogRoot>
</template>
