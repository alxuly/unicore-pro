import { mount } from 'svelte'
import './app.css'
import './system.css'
import App from './App.svelte'

const platform = (navigator as any).userAgentData?.platform || navigator.platform || ''
document.documentElement.dataset.os = /mac/i.test(platform) ? 'mac' : /win/i.test(platform) ? 'windows' : 'linux'

export default mount(App, { target: document.getElementById('app')! })
