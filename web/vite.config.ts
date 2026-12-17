import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { resolve } from 'path'
import AutoImport from 'unplugin-auto-import/vite'
import tailwindcss from '@tailwindcss/vite'
import svgr from 'vite-plugin-svgr';
import { virtualMemoryBrickPlugin } from './plugins/virtualMemoryBrick'

// https://vite.dev/config/
export default defineConfig({
  server: {
    host: '0.0.0.0', // Allow access via the host IP address.
    port: 5175,
    proxy: {
      // Forward both /api and its subpaths to the backend.
      '/api': {
        target: 'http://localhost:5175',
        changeOrigin: true,

        // Configure the proxy for all API paths, including /api/token.
        configure: (proxy) => {
          // Log proxy connection errors.
          proxy.on('error', (err) => {
            console.log('代理错误:', err)
          })
        }
      },
    },
  },
  plugins: [
    virtualMemoryBrickPlugin({ root: __dirname }),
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
  base: './', // Use relative URLs so assets resolve under any deployment path.
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    assetsDir: 'assets', // Directory for static assets
    sourcemap: false, // Disable source maps in production.
    rollupOptions: {
      input: {
        main: resolve(__dirname, 'index.html'),
      },
      output: {
        // Group dependencies into separate chunks.
        manualChunks: (id) => {
          if (id.includes('node_modules')) {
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
            // Other third-party libraries
            return 'vendor';
          }
        },
        // Output file names
        chunkFileNames: 'assets/js/[name]-[hash].js',
        entryFileNames: 'assets/js/[name]-[hash].js',
        assetFileNames: 'assets/[ext]/[name]-[hash].[ext]',
      },
    },
    // Terser is installed as a devDependency for production builds.
    minify: 'terser',
    terserOptions: {
      compress: {
        drop_console: false, // Keep console calls.
        drop_debugger: true, // Remove debugger statements.
      },
    },
  },
})