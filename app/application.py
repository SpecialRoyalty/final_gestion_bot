from app.services.context import Context
from app.services.readiness import Readiness
from app.services.monitoring import Monitoring
from app.handlers.screens import Screens
from app.handlers.callbacks import Callbacks
from app.handlers.legacy_payments import LegacyPayments
from app.handlers.router import Router
from app.handlers.payments import PaymentScreens
from app.services.moderation import Moderation
from app.services.scheduler import Scheduler
from app.services.payments import ManualPayments


from app.handlers.welcome import Welcome

from app.handlers.workflows import MemberWorkflows

from app.handlers.advertising import Advertising

from app.services.promotions import Promotions

from app.handlers.trials import Trials

from app.services.invite_links import InviteLinks

from app.services.recovery import Recovery
from app.services.portal_moves import PortalMoves

from app.handlers.replacement import Replacement

from app.services.fair_access import FairAccess

from app.services.unlocks import Unlocks

from app.services.engagement import Engagement

class App(Engagement, Unlocks, FairAccess, Replacement, PortalMoves, Recovery, InviteLinks, Trials, Promotions, Advertising, MemberWorkflows, Welcome, Readiness, Monitoring, Context, Screens, Callbacks, LegacyPayments, Router,
          Moderation, Scheduler, ManualPayments, PaymentScreens):
    """Composition root: handlers, services and adapters share one application context."""
