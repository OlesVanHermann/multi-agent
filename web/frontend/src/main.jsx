import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import { AuthProvider, LoginForm, useAuth } from './AuthProvider'
import './index.css'

function Root() {
  const { isAuthenticated, loading } = useAuth()

  if (loading) {
    return (
      <div className="loading-screen">
        <div className="spinner"></div>
        <p>Loading...</p>
      </div>
    )
  }

  // Aucun interrupteur de build ne saute l'authentification : l'ancien
  // VITE_SKIP_AUTH est retiré (le backend exige de toute façon un jeton).
  if (!isAuthenticated) {
    return <LoginForm />
  }

  return <App />
}

ReactDOM.createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <AuthProvider>
      <Root />
    </AuthProvider>
  </React.StrictMode>
)
