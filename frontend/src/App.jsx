import { useRef, useEffect, useState, lazy, Suspense } from 'react';
import { BrowserRouter, Routes, Route, Navigate, Outlet, useLocation } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ErrorBoundary } from 'react-error-boundary';
import { Toaster } from 'sonner';
import { Plus } from 'lucide-react';
import ErrorFallback from './components/ui/ErrorBoundary';
import { PageLoader } from './components/ui/LoadingSpinner';
import { useAuthStore } from './store/authStore';
import { useProjectStore } from './store/projectStore';
import useThemeStore from './store/themeStore';

// Lazy loaded shell components so public routes (/login, etc.) do not download the authenticated shell
const CreateProjectModal = lazy(() => import('./components/CreateProjectModal'));
const Sidebar = lazy(() => import('./components/Sidebar'));
const Header = lazy(() => import('./components/Header'));
const CommandPalette = lazy(() => import('./components/CommandPalette'));

// Lazy loaded feature pages
const Dashboard = lazy(() => import('./features/analytics/pages/Dashboard'));
const Projects = lazy(() => import('./features/projects/pages/Projects'));
const Assistant = lazy(() => import('./features/ai/pages/Assistant'));
const Deals = lazy(() => import('./features/crm/pages/Deals'));
const Integrations = lazy(() => import('./features/integrations/pages/Integrations'));
const IntegrationsManagement = lazy(() => import('./features/integrations/pages/IntegrationsManagement'));
const MetaCallback = lazy(() => import('./features/social/pages/MetaCallback'));
const TikTokCallback = lazy(() => import('./features/integrations/pages/TikTokCallback'));
const ShopifyCallback = lazy(() => import('./features/integrations/pages/ShopifyCallback'));
const PrivacyPolicy = lazy(() => import('./features/common/pages/PrivacyPolicy'));
const TermsOfService = lazy(() => import('./features/common/pages/TermsOfService'));
const AcceptInvitation = lazy(() => import('./features/auth/pages/AcceptInvitation'));
const VerifyEmail = lazy(() => import('./features/auth/pages/VerifyEmail'));
const Messages = lazy(() => import('./features/messages/pages/Messages'));
const Orders = lazy(() => import('./features/orders/pages/Orders'));
const OrderTracking = lazy(() => import('./features/orders/pages/OrderTracking'));
const Products = lazy(() => import('./features/products/pages/Products'));
const BotTraining = lazy(() => import('./features/ai/pages/BotTraining'));
const SocialMedia = lazy(() => import('./features/social/pages/SocialMedia'));
const DripCampaigns = lazy(() => import('./features/crm/pages/DripCampaigns'));
const Payments = lazy(() => import('./features/billing/pages/Payments'));
const Reports = lazy(() => import('./features/analytics/pages/Reports'));
const Subscription = lazy(() => import('./features/billing/pages/Subscription'));
const UsageDashboard = lazy(() => import('./features/analytics/pages/UsageDashboard'));
const FinancialCommandCenter = lazy(() => import('./features/finance/pages/FinancialCommandCenter'));
const Settings = lazy(() => import('./features/common/pages/Settings'));
const About = lazy(() => import('./features/common/pages/About'));

const Login = lazy(() => import('./features/auth/pages/Login'));
// Create query client
const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      retry: 1,
      staleTime: 5 * 60 * 1000, // 5 minutes
    },
  },
});

// Protected Route Component
function ProtectedRoute({ children }) {
  const { isAuthenticated, isLoading } = useAuthStore();

  // Testing mode - bypass authentication
  const testingMode = import.meta.env.VITE_TESTING_MODE === 'true';

  if (testingMode) {
    return children;
  }

  if (isLoading) {
    return <PageLoader text="Authenticating..." />;
  }

  if (!isAuthenticated) {
    return <Navigate to="/login" replace />;
  }

  return children;
}

// Main Layout
function MainLayout() {
  const location = useLocation();
  const drawer = useRef(null);
  const [compact, setCompact] = useState(() => window.matchMedia('(max-width: 1023px)').matches);
  useEffect(() => {
    const query = window.matchMedia('(max-width: 1023px)');
    const resize = () => setCompact(query.matches);
    query.addEventListener('change', resize);
    return () => query.removeEventListener('change', resize);
  }, []);
  useEffect(() => { drawer.current?.close(); }, [location.key]);
  const isInbox = location.pathname.startsWith('/inbox') || location.pathname.startsWith('/messages');
  const testingMode = import.meta.env.VITE_TESTING_MODE === 'true';
  const [showCreateProject, setShowCreateProject] = useState(false);
  const { currentProject, projects, loadProjects } = useProjectStore();

  useEffect(() => {
    loadProjects();
  }, [loadProjects]);

  return (
    <div className="flex h-screen h-dvh bg-[#030712] overflow-hidden selection:bg-sky-500/30 selection:text-white relative">
      {/* Static Ambient Radial Gradients (GPU-lightweight) */}
      <div
        className="fixed inset-0 pointer-events-none overflow-hidden z-0"
        style={{
          backgroundImage:
            'radial-gradient(circle at 25% 10%, rgba(14,165,233,0.12), transparent 45%), radial-gradient(circle at 85% 45%, rgba(99,102,241,0.10), transparent 45%), radial-gradient(circle at 40% 90%, rgba(6,182,212,0.08), transparent 50%)',
        }}
      />

      {compact ? (
        <dialog ref={drawer} aria-label="Main navigation"
          className="m-0 h-dvh max-h-none bg-slate-950 text-white backdrop:bg-black/70">
          <button type="button" className="w-full p-3 text-start focus-visible:ring-2"
            onClick={() => drawer.current.close()}>× Close menu</button>
          <div className="flex h-[calc(100dvh-3rem)]" onClick={event => {
            if (event.target.closest('a')) drawer.current.close();
          }}>
            <Sidebar />
          </div>
        </dialog>
      ) : <Sidebar />}
      <div className="flex-1 flex flex-col min-w-0 h-full relative overflow-hidden bg-[#070b18]/90 border-l border-white/10 z-10 shadow-[inset_0_1px_1px_rgba(255,255,255,0.08)]">
        {compact && (
          <button type="button" aria-haspopup="dialog" onClick={() => drawer.current.showModal()}
            className="self-start px-4 py-3 text-sm font-semibold text-white focus-visible:ring-2">
            ☰ Menu
          </button>
        )}
        <Header />
        <main className={`flex-1 min-w-0 min-h-0 h-full flex flex-col ${isInbox ? 'overflow-hidden' : 'overflow-y-auto overflow-x-hidden custom-scrollbar'}`}>
          <Outlet />
        </main>

        {/* Floating Action Button for Project Creation */}
        {(!currentProject || projects.length === 0) && (
          <button
            onClick={() => setShowCreateProject(true)}
            className="fixed bottom-10 right-10 w-16 h-16 bg-gradient-to-r from-accent-500 to-accent-600 hover:from-accent-600 hover:to-accent-700 text-white rounded-full shadow-neon-glow hover:shadow-[0_0_30px_rgba(14,165,233,0.6)] transition-all duration-300 flex items-center justify-center z-40 group border border-white/20"
            title="Create New Project"
          >
            <Plus className="w-8 h-8 group-hover:rotate-90 transition-transform duration-300" />
          </button>
        )}
      </div>

      {/* Create Project Modal */}
      <Suspense fallback={null}>
        {showCreateProject && (
          <CreateProjectModal
            isOpen={showCreateProject}
            onClose={() => setShowCreateProject(false)}
          />
        )}
        {/* Global Command Palette */}
        <CommandPalette />
      </Suspense>
    </div>
  );
}

function App() {
  const initializeAuth = useAuthStore(state => state.initialize);
  const initializeTheme = useThemeStore(state => state.initialize);

  useEffect(() => {
    initializeAuth();
    initializeTheme();
  }, [initializeAuth, initializeTheme]);

  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <ErrorBoundary FallbackComponent={ErrorFallback}>
          <Suspense fallback={<PageLoader />}>
            <Routes>
              {/* Public Routes */}
              <Route path="/login" element={<Login />} />
              <Route path="/accept-invitation" element={<AcceptInvitation />} />
              <Route path="/verify-email" element={<VerifyEmail />} />
              <Route path="/privacy-policy" element={<PrivacyPolicy />} />
              <Route path="/terms" element={<TermsOfService />} />
              <Route path="/terms-of-service" element={<TermsOfService />} />

              {/* Protected Routes */}
              <Route
                element={
                  <ProtectedRoute>
                    <MainLayout />
                  </ProtectedRoute>
                }
              >
              <Route path="/" element={<Dashboard />} />
              <Route path="/projects" element={<Projects />} />
              <Route path="/assistant" element={<Assistant />} />
              <Route path="/integrations" element={<Integrations />} />
              <Route path="/deals" element={<Deals />} />
              <Route path="/integrations/manage" element={<IntegrationsManagement />} />
              <Route path="/integrations/meta/callback" element={<MetaCallback />} />
              <Route path="/integrations/tiktok/callback" element={<TikTokCallback />} />
              <Route path="/integrations/shopify/callback" element={<ShopifyCallback />} />
              <Route path="/orders" element={<Orders />} />
              <Route path="/order-tracking" element={<OrderTracking />} />
              <Route path="/messages" element={<Messages />} />
              <Route path="/inbox" element={<Messages />} />
              <Route path="/products" element={<Products />} />
              <Route path="/bot-training" element={<BotTraining />} />
              <Route path="/social-media" element={<SocialMedia />} />
              <Route path="/campaigns" element={<DripCampaigns />} />
              <Route path="/payments" element={<Payments />} />
              <Route path="/reports" element={<Reports />} />
              <Route path="/subscription" element={<Subscription />} />
              <Route path="/usage" element={<UsageDashboard />} />
              <Route path="/finance" element={<FinancialCommandCenter />} />
              <Route path="/settings" element={<Settings />} />
              <Route path="/about" element={<About />} />
              <Route path="*" element={<Navigate to="/" replace />} />
            </Route>
          </Routes>
          </Suspense>
        </ErrorBoundary>
      </BrowserRouter>

      {/* Toast Notifications */}
      <Toaster
        position="top-right"
        toastOptions={{
          style: {
            background: 'rgba(15, 23, 42, 0.95)',
            border: '1px solid rgba(14, 165, 233, 0.3)',
            backdropFilter: 'blur(20px)',
            color: '#fff',
          },
        }}
      />
    </QueryClientProvider>
  );
}

export default App;
