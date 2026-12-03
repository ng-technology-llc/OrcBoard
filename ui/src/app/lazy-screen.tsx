/**
 * 按需加载的载入方式（#1244）。实现在 ui/lazy-screen.tsx（#1484：工作台的块也要用，而画面层不许引用 app）。
 * 这里只转出，登记表与外壳照旧从这里引用。
 */
export { ScreenLoading, lazyScreen, type LazyOptions } from '../ui/lazy-screen';
