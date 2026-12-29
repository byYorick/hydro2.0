<template>
  <div
    v-if="showEngage || showRelease"
    class="flex flex-col items-stretch gap-1.5"
    data-testid="zone-estop-control"
  >
    <Button
      v-if="showEngage"
      variant="danger"
      size="lg"
      type="button"
      class="w-full font-semibold ring-2 ring-[color:var(--status-critical)] sm:w-auto"
      data-testid="zone-estop-engage"
      :disabled="engaging"
      @click="confirmOpen = true"
    >
      {{ active ? 'Повторить остановку' : 'Аварийная остановка' }}
    </Button>
    <Button
      v-if="showRelease"
      variant="outline"
      size="md"
      type="button"
      class="w-full sm:w-auto"
      data-testid="zone-estop-release"
      :disabled="busy"
      @click="openRelease"
    >
      {{ releaseLabel }}
    </Button>
    <p
      v-if="solutionLabel"
      class="text-xs text-[color:var(--text-muted)]"
      data-testid="zone-estop-solution"
    >
      {{ solutionLabel }}
    </p>

    <Modal
      :open="confirmOpen"
      title="Аварийная остановка"
      data-testid="zone-estop-confirm-modal"
      @close="confirmOpen = false"
    >
      <p class="text-sm text-[color:var(--text-primary)]">
        Включающие команды зоны будут заблокированы. Узлам будет отправлена команда отключения выходов. Подтверждение остановки появится после их ответов.
      </p>
      <template #footer>
        <Button
          variant="danger"
          size="sm"
          type="button"
          data-testid="zone-estop-confirm"
          :disabled="engaging"
          @click="confirmEngage"
        >
          Остановить
        </Button>
      </template>
    </Modal>

    <Modal
      :open="releaseOpen"
      :title="releaseLabel"
      data-testid="zone-estop-release-modal"
      @close="releaseOpen = false"
    >
      <div class="space-y-2">
        <p class="text-sm text-[color:var(--text-primary)]">
          {{ confirming
            ? 'Подтвердите, что выходы проверены на месте и причину остановки устранили. Этот шаг снимет запрет.'
            : 'Узлам будет отправлен запрос выхода из безопасного режима. Сервер сохранит запрет до отдельного подтверждения.' }}
        </p>
        <label class="block text-sm text-[color:var(--text-primary)]">
          Причина
          <textarea
            v-model="reason"
            class="input-field mt-1 min-h-24 w-full"
            maxlength="500"
            data-testid="zone-estop-release-reason"
            @input="reasonTouched = true"
          ></textarea>
        </label>
        <p
          v-if="reasonTouched && !reasonValid"
          class="text-xs text-[color:var(--status-critical)]"
          data-testid="zone-estop-release-error"
        >
          Укажите причину не короче 3 символов.
        </p>
      </div>
      <template #footer>
        <Button
          variant="danger"
          size="sm"
          type="button"
          data-testid="zone-estop-release-confirm"
          :disabled="busy || !reasonValid"
          @click="confirmRelease"
        >
          {{ releaseLabel }}
        </Button>
      </template>
    </Modal>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import Button from '@/Components/Button.vue'
import Modal from '@/Components/Modal.vue'
import type { EstopDeliveryStatus } from '@/types/ZoneEstop'

interface Props {
  active: boolean
  eventId?: number | null
  physicalActive?: boolean
  stopStatus?: EstopDeliveryStatus
  releaseStatus?: EstopDeliveryStatus
  busy?: boolean
  engaging?: boolean
  canEngage: boolean
  canRelease: boolean
  solutionLabel?: string | null
}

const props = withDefaults(defineProps<Props>(), {
  busy: false,
  solutionLabel: null,
})

const emit = defineEmits<{
  engage: []
  release: [reason: string]
}>()

const confirmOpen = ref(false)
const releaseOpen = ref(false)
const reason = ref('')
const reasonTouched = ref(false)

const showEngage = computed(() => props.canEngage)
const confirming = computed(() => props.releaseStatus === 'confirmed')
const showRelease = computed(() => props.canRelease && props.active && !props.physicalActive
  && !!props.eventId && (props.stopStatus === 'confirmed' || confirming.value))
const releaseLabel = computed(() => confirming.value ? 'Подтвердить снятие' : 'Запросить снятие')
watch(() => [props.eventId, props.releaseStatus, showRelease.value], () => { releaseOpen.value = false })
const reasonValid = computed(() => reason.value.trim().length >= 3)

function confirmEngage(): void {
  confirmOpen.value = false
  emit('engage')
}

function openRelease(): void {
  reason.value = ''
  reasonTouched.value = false
  releaseOpen.value = true
}

function confirmRelease(): void {
  reasonTouched.value = true
  if (!reasonValid.value || !showRelease.value || !releaseOpen.value) return
  const nextReason = reason.value.trim()
  releaseOpen.value = false
  emit('release', nextReason)
}
</script>
