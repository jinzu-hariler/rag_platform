import { createApp } from 'vue'
import ElementPlus from 'element-plus'
import { Odometer, UploadFilled, DataAnalysis, Warning, Delete, Upload, Cloudy,
  View, Finished, VideoPlay, Refresh, ArrowRight, InfoFilled, Download, Search, Document, Plus } from '@element-plus/icons-vue'
import 'element-plus/dist/index.css'
import './styles.css'
import App from './App.vue'

const app = createApp(App)
for (const [name, component] of Object.entries({ Odometer, UploadFilled, DataAnalysis, Warning, Delete, Upload, Cloudy,
  View, Finished, VideoPlay, Refresh, ArrowRight, InfoFilled, Download, Search, Document, Plus })) {
  app.component(name, component)
}
app.use(ElementPlus).mount('#app')
