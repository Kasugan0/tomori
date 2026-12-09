import type { PaginatedResponse } from '@/shared/types'

const LIST_PAGE_SIZE = 100
const MAX_CONCURRENT_REQUESTS = 5
let activeRequests = 0
const waiting: Array<() => void> = []

async function limitedFetch<T>(fetchPage: () => Promise<T>): Promise<T> {
  if (activeRequests >= MAX_CONCURRENT_REQUESTS) {
    await new Promise<void>((resolve) => waiting.push(resolve))
  } else {
    activeRequests++
  }
  try {
    return await fetchPage()
  } finally {
    const next = waiting.shift()
    if (next) next()
    else activeRequests--
  }
}

/**
 * 后端列表端点 page_size 上限统一为 100（各路由 Query(le=100)）。
 * 需要全量数据的视图（调度看板队列、维修待办、metadata 选项源）
 * 必须循环翻页拉取，仅取首页会让旧数据不可见。
 */
export async function fetchAllPages<T>(
  fetchPage: (page: number, pageSize: number) => Promise<PaginatedResponse<T>>,
): Promise<T[]> {
  const first = await limitedFetch(() => fetchPage(1, LIST_PAGE_SIZE))
  const pageCount = Math.ceil(first.total / LIST_PAGE_SIZE)
  const pages: T[][] = [first.items]
  let nextPage = 2
  async function fetchRemaining(): Promise<void> {
    while (nextPage <= pageCount) {
      const page = nextPage++
      const response = await limitedFetch(() => fetchPage(page, LIST_PAGE_SIZE))
      pages[page - 1] = response.items
    }
  }
  await Promise.all(Array.from({ length: Math.min(MAX_CONCURRENT_REQUESTS, pageCount - 1) }, fetchRemaining))
  return pages.flat()
}
