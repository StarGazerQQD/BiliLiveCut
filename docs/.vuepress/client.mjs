import { defineClientConfig } from 'vuepress/client'
import TechHome from './components/TechHome.vue'
import './styles/theme.css'
import './styles/home.css'

export default defineClientConfig({
  enhance({ app }) {
    app.component('TechHome', TechHome)
  },
})
