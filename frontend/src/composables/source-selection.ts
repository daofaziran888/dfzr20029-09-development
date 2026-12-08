/**
 * 信息源跨页点选集合。
 *
 * 接班人需要带着已点选的来源跨页继续办理：集合放在模块级响应式状态里，
 * 翻页追加行、甚至在模块间来回切换都不会丢失已选编号；
 * 同步交接清单时再按当前查询范围过滤，避免别的源名称范围混入。
 */
import { ref } from 'vue'

export const selectedSourceIds = ref<Set<number>>(new Set())

export function isSelected(id: number): boolean {
  return selectedSourceIds.value.has(id)
}

export function toggleSelected(id: number): void {
  const next = new Set(selectedSourceIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selectedSourceIds.value = next
}

export function selectIds(ids: number[], selected: boolean): void {
  const next = new Set(selectedSourceIds.value)
  for (const id of ids) {
    if (selected) next.add(id)
    else next.delete(id)
  }
  selectedSourceIds.value = next
}

export function clearSelection(): void {
  selectedSourceIds.value = new Set()
}

export function selectedCount(): number {
  return selectedSourceIds.value.size
}
