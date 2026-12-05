import { Suspense, lazy, type ComponentType } from 'react'
import { Navigate, createBrowserRouter } from 'react-router-dom'
import { AdminRoute } from './components/AdminRoute'
import { RequireAuth } from './components/RequireAuth'
import { RootLayout } from './layouts/RootLayout'
import { CartPage } from './pages/CartPage'
import { CatalogPage } from './pages/CatalogPage'
import { CategoryPage } from './pages/CategoryPage'
import { ContactPage } from './pages/ContactPage'
import { ForgotPasswordPage } from './pages/ForgotPasswordPage'
import { HomePage } from './pages/HomePage'
import { LegalPage } from './pages/LegalPage'
import { LoginPage } from './pages/LoginPage'
import { NotFoundPage } from './pages/NotFoundPage'
import { OrderConfirmationPage } from './pages/OrderConfirmationPage'
import { ProductPage } from './pages/ProductPage'
import { PromotionsPage } from './pages/PromotionsPage'
import { RegisterPage } from './pages/RegisterPage'
import { ResetPasswordPage } from './pages/ResetPasswordPage'
import { SearchPage } from './pages/SearchPage'

// Admin, account and checkout are split into their own chunks so public shop
// visitors don't download them; public pages stay eager.
function lazyPage(load: () => Promise<Record<string, ComponentType>>, name: string) {
  const Page = lazy(() => load().then((m) => ({ default: m[name] })))
  return function LazyPage() {
    return (
      <Suspense fallback={<p className="px-4 py-8 text-slate-500">Зареждане...</p>}>
        <Page />
      </Suspense>
    )
  }
}

// After a redeploy an open tab still points at the old chunk hashes, which no
// longer exist; reload once to pick up the new index.html (guarded so a truly
// broken chunk can't cause a reload loop).
window.addEventListener('vite:preloadError', () => {
  try {
    const last = Number(sessionStorage.getItem('chunk-reload-at') || 0)
    if (Date.now() - last < 10_000) return
    sessionStorage.setItem('chunk-reload-at', String(Date.now()))
  } catch {
    return
  }
  window.location.reload()
})

const AccountLayout = lazyPage(() => import('./layouts/AccountLayout'), 'AccountLayout')
const AdminLayout = lazyPage(() => import('./layouts/AdminLayout'), 'AdminLayout')
const AccountAddressesPage = lazyPage(() => import('./pages/account/AccountAddressesPage'), 'AccountAddressesPage')
const AccountChangePasswordPage = lazyPage(() => import('./pages/account/AccountChangePasswordPage'), 'AccountChangePasswordPage')
const AccountFavoritesPage = lazyPage(() => import('./pages/account/AccountFavoritesPage'), 'AccountFavoritesPage')
const AccountInvoicesPage = lazyPage(() => import('./pages/account/AccountInvoicesPage'), 'AccountInvoicesPage')
const AccountOrderDetailPage = lazyPage(() => import('./pages/account/AccountOrderDetailPage'), 'AccountOrderDetailPage')
const AccountOrdersPage = lazyPage(() => import('./pages/account/AccountOrdersPage'), 'AccountOrdersPage')
const AccountProfilePage = lazyPage(() => import('./pages/account/AccountProfilePage'), 'AccountProfilePage')
const AdminBackupsPage = lazyPage(() => import('./pages/admin/AdminBackupsPage'), 'AdminBackupsPage')
const AdminChatPage = lazyPage(() => import('./pages/admin/AdminChatPage'), 'AdminChatPage')
const AdminCustomerDetailPage = lazyPage(() => import('./pages/admin/AdminCustomerDetailPage'), 'AdminCustomerDetailPage')
const AdminCustomersPage = lazyPage(() => import('./pages/admin/AdminCustomersPage'), 'AdminCustomersPage')
const AdminDesignsPage = lazyPage(() => import('./pages/admin/AdminDesignsPage'), 'AdminDesignsPage')
const AdminBannersPage = lazyPage(() => import('./pages/admin/AdminBannersPage'), 'AdminBannersPage')
const AdminDashboardPage = lazyPage(() => import('./pages/admin/AdminDashboardPage'), 'AdminDashboardPage')
const AdminNotificationsPage = lazyPage(() => import('./pages/admin/AdminNotificationsPage'), 'AdminNotificationsPage')
const AdminPigeonExpressPage = lazyPage(() => import('./pages/admin/AdminPigeonExpressPage'), 'AdminPigeonExpressPage')
const AdminProductsPage = lazyPage(() => import('./pages/admin/AdminProductsPage'), 'AdminProductsPage')
const AdminCouponsPage = lazyPage(() => import('./pages/admin/AdminCouponsPage'), 'AdminCouponsPage')
const AdminPromotionsPage = lazyPage(() => import('./pages/admin/AdminPromotionsPage'), 'AdminPromotionsPage')
const CheckoutPage = lazyPage(() => import('./pages/CheckoutPage'), 'CheckoutPage')

export const router = createBrowserRouter([
  {
    path: '/',
    element: <RootLayout />,
    children: [
      { index: true, element: <HomePage /> },
      { path: 'category/:slug', element: <CategoryPage /> },
      { path: 'product/:slug', element: <ProductPage /> },
      { path: 'search', element: <SearchPage /> },
      { path: 'promotions', element: <PromotionsPage /> },
      { path: 'catalog', element: <CatalogPage /> },
      { path: 'cart', element: <CartPage /> },
      { path: 'login', element: <LoginPage /> },
      { path: 'register', element: <RegisterPage /> },
      { path: 'forgot-password', element: <ForgotPasswordPage /> },
      { path: 'reset-password/:uid/:token', element: <ResetPasswordPage /> },
      { path: 'checkout', element: <CheckoutPage /> },
      { path: 'order-confirmation', element: <OrderConfirmationPage /> },
      { path: 'about', element: <LegalPage slug="about-us" /> },
      { path: 'contact', element: <ContactPage /> },
      { path: 'terms', element: <LegalPage slug="terms-and-conditions" /> },
      { path: 'privacy-policy', element: <LegalPage slug="privacy-policy" /> },
      { path: 'cookie-policy', element: <LegalPage slug="cookie-policy" /> },
      { path: 'returns', element: <LegalPage slug="returns-and-withdrawal" /> },
      // Pre-restructure admin routes — kept as redirects so nothing bookmarked
      // this session breaks; the real pages now live under /admin/*.
      // (`/promotions` itself is no longer one of these — it's now the real
      // public promotions listing above; nothing links to the admin manager
      // via this path, only via /admin/promotions directly.)
      { path: 'products', element: <Navigate to="/admin/products" replace /> },
      { path: 'notifications', element: <Navigate to="/admin/orders" replace /> },
      {
        path: 'account',
        element: (
          <RequireAuth>
            <AccountLayout />
          </RequireAuth>
        ),
        children: [
          { index: true, element: <Navigate to="profile" replace /> },
          { path: 'profile', element: <AccountProfilePage /> },
          { path: 'orders', element: <AccountOrdersPage /> },
          { path: 'orders/:number', element: <AccountOrderDetailPage /> },
          { path: 'invoices', element: <AccountInvoicesPage /> },
          { path: 'addresses', element: <AccountAddressesPage /> },
          { path: 'favorites', element: <AccountFavoritesPage /> },
          { path: 'password', element: <AccountChangePasswordPage /> },
        ],
      },
      { path: '*', element: <NotFoundPage /> },
    ],
  },
  {
    path: '/admin',
    element: (
      <AdminRoute>
        <AdminLayout />
      </AdminRoute>
    ),
    children: [
      { index: true, element: <AdminDashboardPage /> },
      { path: 'customers', element: <AdminCustomersPage /> },
      { path: 'customers/:id', element: <AdminCustomerDetailPage /> },
      { path: 'orders', element: <AdminNotificationsPage /> },
      { path: 'products', element: <AdminProductsPage /> },
      { path: 'promotions', element: <AdminPromotionsPage /> },
      { path: 'coupons', element: <AdminCouponsPage /> },
      { path: 'chat', element: <AdminChatPage /> },
      { path: 'pigeon-express', element: <AdminPigeonExpressPage /> },
      { path: 'design', element: <AdminDesignsPage /> },
      { path: 'banners', element: <AdminBannersPage /> },
      { path: 'backups', element: <AdminBackupsPage /> },
    ],
  },
])
