import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { resolve } from 'path'
import AutoImport from 'unplugin-auto-import/vite'
import tailwindcss from '@tailwindcss/vite'
import svgr from 'vite-plugin-svgr';
import { viteStaticCopy } from 'vite-plugin-static-copy'
import { virtualMemoryBrickPlugin } from './plugins/virtualMemoryBrick'

const previewDependencies = /\/node_modules\/(?:@open-file-viewer|@aiden0z|prismjs|pdfjs-dist|docx-preview|mammoth|heic2any|hls\.js|ag-psd|utif|emf-converter)\//

// https://vite.dev/config/
export default defineConfig({
  server: {
    host: '0.0.0.0', // 支持通过IP地址访问
    port: 5175,
    proxy: {
      // 主要API代理，支持 /api 和 /api/* 格式
      '/api': {
        target: 'http://localhost:5175',
        changeOrigin: true,

        // 匹配所有以/api开头的请求，包括/api/token
        configure: (proxy) => {
          // 确保能够匹配/api/token这样的路径
          proxy.on('error', (err) => {
            console.log('代理错误:', err)
          })
        }
      },
    },
  },
  plugins: [
    virtualMemoryBrickPlugin({ root: __dirname }),
    viteStaticCopy({ targets: [
      { src: 'node_modules/pdfjs-dist/cmaps', dest: 'assets/pdfjs' },
      { src: 'node_modules/pdfjs-dist/standard_fonts', dest: 'assets/pdfjs' },
    ] }),
    tailwindcss(),
    react(),
    AutoImport({
      imports: ['react', 'react-router-dom'],
      dts: 'public/auto-imports.d.ts',
    }),
    svgr({ svgrOptions: { icon: true } }),
  ],
  css: {
    modules: {
      generateScopedName: '[name]__[local]___[hash:base64:5]',
      localsConvention: 'camelCaseOnly',
    },
  },
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
      'x6-html-shape': resolve(__dirname, 'src/vendor/x6-html-shape/index.js'),
      'x6-html-shape/dist/react': resolve(__dirname, 'src/vendor/x6-html-shape/react.js'),
      'x6-html-shape/dist/utils.js': resolve(__dirname, 'src/vendor/x6-html-shape/utils.js'),
    },
  },
  base: './', // 使用相对路径，确保资源能正确加载
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    assetsDir: 'assets', // 静态资源目录
    sourcemap: false, // 生产环境不生成 sourcemap
    rollupOptions: {
      input: {
        main: resolve(__dirname, 'index.html'),
      },
      output: {
        // 分块策略
        manualChunks: (id) => {
          if (id.includes('node_modules')) {
            // 预览套件懒加载，Prism 的语言扩展须在 core 初始化之后运行。
            if (previewDependencies.test(id)) return;
            if (id.includes('react') || id.includes('react-dom')) {
              return 'react-vendor';
            }
            if (id.includes('react-router')) {
              return 'router-vendor';
            }
            if (id.includes('antd')) {
              return 'antd-vendor';
            }
            if (id.includes('echarts')) {
              return 'echarts-vendor';
            }
            // 其他第三方库
            return 'vendor';
          }
        },
        // 输出文件命名
        chunkFileNames: 'assets/js/[name]-[hash].js',
        entryFileNames: 'assets/js/[name]-[hash].js',
        assetFileNames: ({ names }) => names.some(name => name.endsWith('.mjs'))
          ? 'assets/js/[name]-[hash].js' : 'assets/[ext]/[name]-[hash].[ext]',
      },
    },
    // 压缩配置
    minify: 'terser',
    terserOptions: {
      compress: {
        drop_console: false, // 移除 console
        drop_debugger: true, // 移除 debugger
      },
    },
  },
})
