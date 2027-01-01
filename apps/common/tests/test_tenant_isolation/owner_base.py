"""Shared set-up for the tenant isolation suite over the owner API: Ana and Ben each own a Santé
site, every owner switch is on, and everything a route could write to is snapshotted so a test
can prove a refused request changed nothing."""
import itertools
from datetime import timedelta
from unittest import mock

from django.apps import apps as django_apps
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone

from apps.accounts.tests.base import ORIGIN
from apps.billing import plan
from apps.billing.models import BankTransferPayment, Subscription
from apps.billing.tests.base import JPEG, submit, transfers_on
from apps.catalog.models import CatalogProduct
from apps.catalog.tests.base import FakeMedia, designate, image_file, make_product
from apps.invoices import services as invoice_services
from apps.invoices.tests.test_scans import MemoryScanStore
from apps.education.models import ProductArticle
from apps.members.models import DistributorInvite, MemberNotice
from apps.inbox.models import Contact, ContactGroup
from apps.inquiries.models import InquiryBroadcast, InquiryMessageImage, InquiryComment, InquiryCommentRule, InquiryConnection, InquiryPost
from apps.inquiries.tests import base as inquiries_base
from cryptography.fernet import Fernet
from apps.meta_ads.tests.base import CODE, KEY, PIXEL, TOKEN, FakeMeta, configure
from apps.activation_cards.models import ActivationCard
from apps.pack import constants as PACK
from apps.payments import crypto as payment_crypto
from apps.pack.models import SanteRegistration
from apps.pack.tests.owner_base import ADD_ADDRESS, make_order
from apps.payments.models import SitePaymentAccount
from apps.shop import constants as SHOP
from apps.shop.models import ProductReview
from apps.shop.tests.owner_base import make_order as make_shop_order
from apps.payments.tests.base import BANK, make_payment_account, qr_file, stored_files, use_local_private_store
from apps.sites.models import Site
from apps.training.models import Course, Lesson, LiveTraining, Module
from apps.training.tests.stream_fake import FakeBunny, set_library
from apps.media_library.models import MediaAsset
from apps.media_library.tests.base import FakeStore, HEAD, RW_SETTINGS, rw_blob_url
from apps.sites.tests.api_base import SitesApiTestCase
from apps.sites.tests.test_isolation import PROFILE_BODY, SITE_BODY
from apps.statements.models import BillingProfile
from apps.statements.tests.base import make_book, make_item, make_staff
from apps.statements.tests.test_owner_api import PDF_BYTES, PROFILE, issue_for
from apps.common import private_files

BEN_WC_REF = "wc_" + "f0e1d2c3b4a5" * 2  # Ben's website-chat conversation
MISSING_SITE = "site_00000000000000000000"
MISSING_CHILD = {
    "order_id": "pko_00000000000000000000",
    "proof_id": "pps_00000000000000000000",
    "account_id": "pay_00000000000000000000",
    "payment_id": "btp_00000000000000000000",
    "product_id": "prod_00000000000000000000",
    "card_id": "acd_00000000000000000000",
    "broadcast_id": "ibc_00000000000000000000",
    "image_id": "imi_00000000000000000000",
    "member_id": "mem_00000000000000000000",
    "notice_id": "ntc_00000000000000000000",
    "template_id": "sqr_00000000000000000000",
    "article_id": "part_00000000000000000000",
    "invite_id": "dsi_00000000000000000000",
    "course_id": "crs_00000000000000000000",
    "module_id": "mdl_00000000000000000000",
    "lesson_id": "lsn_00000000000000000000",
    "live_id": "liv_00000000000000000000",
    "asset_id": "mda_00000000000000000000",
    "invoice_id": "mbi_00000000000000000000000000",
    "review_id": "review_00000000000000000000",
    "number": "NOBS-2026-000000",
    "ref": "wc_000000000000000000000000",  # a conversation ref of no site of ours
    "contact_id": "cont_00000000000000000000",
    "group_id": "grp_00000000000000000000",
}
PLACEHOLDERS = tuple("{%s}" % name for name in MISSING_CHILD)

# Every route under /v1/sites/{site_id}/, in the order the control test calls them (a payment is
# sent before it is read, a cancellation before it is withdrawn). Key: (method, path template).
# Value: the status the signed-in owner gets. The guard test fails when this list and the
# URLconf differ.
OWNER_ROUTES = {
    # sites
    ("GET", "/sites/{site_id}/"): 200,
    ("PATCH", "/sites/{site_id}/"): 200,
    ("GET", "/sites/{site_id}/overview/"): 200,  # the Overview figures (ClickUp z8uq9muqqw)
    ("GET", "/sites/{site_id}/overview/sns/"): 200,  # the SNS list of last month
    ("GET", "/sites/{site_id}/business-profile/"): 200,
    ("PATCH", "/sites/{site_id}/business-profile/"): 200,
    ("POST", "/sites/{site_id}/business-profile/seal/"): 200,
    ("GET", "/sites/{site_id}/business-profile/seal/"): 200,
    ("DELETE", "/sites/{site_id}/business-profile/seal/"): 200,
    # members (the Subscriber's member search and referral username)
    ("GET", "/sites/{site_id}/members/"): 200,
    ("GET", "/sites/{site_id}/members/distributors/"): 200,
    ("POST", "/sites/{site_id}/members/distributors/"): 201,
    ("POST", "/sites/{site_id}/members/distributors/import/"): 200,
    ("POST", "/sites/{site_id}/members/distributors/{invite_id}/rank/"): 200,
    ("PATCH", "/sites/{site_id}/members/distributors/{invite_id}/"): 200,
    ("POST", "/sites/{site_id}/members/{member_id}/username/"): 200,
    ("POST", "/sites/{site_id}/members/{member_id}/inactive/"): 200,
    ("POST", "/sites/{site_id}/members/{member_id}/reactivate/"): 200,
    # the owner link to the Santé member (ClickUp z8uq9mpr5g)
    ("GET", "/sites/{site_id}/owner-link/"): 200,
    ("POST", "/sites/{site_id}/owner-link/send/"): 200,
    ("POST", "/sites/{site_id}/owner-link/verify/"): 400,  # a code never asked for: wrong_code
    ("POST", "/sites/{site_id}/owner-link/unlink/"): 200,
    # member notices (the Subscriber's announcements and promos for their members)
    ("GET", "/sites/{site_id}/member-notices/"): 200,
    ("POST", "/sites/{site_id}/member-notices/"): 201,
    ("PATCH", "/sites/{site_id}/member-notices/{notice_id}/"): 200,
    ("POST", "/sites/{site_id}/member-notices/{notice_id}/image/"): 200,
    ("DELETE", "/sites/{site_id}/member-notices/{notice_id}/image/"): 200,
    ("DELETE", "/sites/{site_id}/member-notices/{notice_id}/"): 200,
    # product articles (the Subscriber's product education for their members)
    ("GET", "/sites/{site_id}/product-articles/"): 200,
    ("POST", "/sites/{site_id}/product-articles/"): 201,
    ("PATCH", "/sites/{site_id}/product-articles/{article_id}/"): 200,
    ("POST", "/sites/{site_id}/product-articles/{article_id}/cover/"): 200,
    ("DELETE", "/sites/{site_id}/product-articles/{article_id}/cover/"): 200,
    ("POST", "/sites/{site_id}/product-articles/{article_id}/images/"): 201,
    ("DELETE", "/sites/{site_id}/product-articles/{article_id}/"): 200,
    # the catalog owner's Product Information editor: 404 for every site that is not the catalog owner
    ("GET", "/sites/{site_id}/pim/{path:rest}"): 404,
    ("POST", "/sites/{site_id}/pim/{path:rest}"): 404,
    ("PATCH", "/sites/{site_id}/pim/{path:rest}"): 404,
    # training (the Subscriber's courses, modules, lessons and live trainings for their members)
    ("GET", "/sites/{site_id}/training/courses/"): 200,
    ("POST", "/sites/{site_id}/training/courses/"): 201,
    ("POST", "/sites/{site_id}/training/courses/reorder/"): 200,
    ("GET", "/sites/{site_id}/training/courses/{course_id}/"): 200,
    ("PATCH", "/sites/{site_id}/training/courses/{course_id}/"): 200,
    ("POST", "/sites/{site_id}/training/courses/{course_id}/image/"): 200,
    ("DELETE", "/sites/{site_id}/training/courses/{course_id}/image/"): 200,
    ("POST", "/sites/{site_id}/training/courses/{course_id}/modules/"): 201,
    ("POST", "/sites/{site_id}/training/courses/{course_id}/modules/reorder/"): 200,
    ("PATCH", "/sites/{site_id}/training/modules/{module_id}/"): 200,
    ("POST", "/sites/{site_id}/training/modules/{module_id}/lessons/"): 201,
    ("POST", "/sites/{site_id}/training/modules/{module_id}/lessons/reorder/"): 200,
    ("PATCH", "/sites/{site_id}/training/lessons/{lesson_id}/"): 200,
    # a lesson's Bunny Stream video (R2): each store uploads into its own library
    ("POST", "/sites/{site_id}/training/lessons/{lesson_id}/video/upload/"): 201,
    ("GET", "/sites/{site_id}/training/lessons/{lesson_id}/video/"): 200,
    ("DELETE", "/sites/{site_id}/training/lessons/{lesson_id}/video/"): 200,
    ("GET", "/sites/{site_id}/training/courses/{course_id}/watch/"): 200,
    ("POST", "/sites/{site_id}/training/lessons/{lesson_id}/image/"): 200,
    ("DELETE", "/sites/{site_id}/training/lessons/{lesson_id}/image/"): 200,
    ("DELETE", "/sites/{site_id}/training/lessons/{lesson_id}/"): 200,
    ("DELETE", "/sites/{site_id}/training/modules/{module_id}/"): 200,
    ("DELETE", "/sites/{site_id}/training/courses/{course_id}/"): 200,
    ("GET", "/sites/{site_id}/training/live/"): 200,
    ("POST", "/sites/{site_id}/training/live/"): 201,
    ("PATCH", "/sites/{site_id}/training/live/{live_id}/"): 200,
    ("POST", "/sites/{site_id}/training/live/{live_id}/thumbnail/"): 200,
    ("DELETE", "/sites/{site_id}/training/live/{live_id}/thumbnail/"): 200,
    ("DELETE", "/sites/{site_id}/training/live/{live_id}/"): 200,
    # media library (the Subscriber's promotion images and videos for their members)
    ("GET", "/sites/{site_id}/media/"): 200,
    ("POST", "/sites/{site_id}/media/"): 201,
    ("POST", "/sites/{site_id}/media/reorder/"): 200,
    ("PATCH", "/sites/{site_id}/media/{asset_id}/"): 200,
    ("POST", "/sites/{site_id}/media/{asset_id}/publish/"): 200,
    ("POST", "/sites/{site_id}/media/{asset_id}/unpublish/"): 200,
    ("POST", "/sites/{site_id}/media/{asset_id}/image/"): 200,
    ("DELETE", "/sites/{site_id}/media/{asset_id}/image/"): 200,
    ("POST", "/sites/{site_id}/media/{asset_id}/image/token/"): 200,
    ("POST", "/sites/{site_id}/media/{asset_id}/image/attach/"): 200,
    ("POST", "/sites/{site_id}/media/{asset_id}/video/token/"): 200,
    ("POST", "/sites/{site_id}/media/{asset_id}/video/attach/"): 200,
    ("DELETE", "/sites/{site_id}/media/{asset_id}/"): 200,
    # domains (the Subscriber's Domain screen; both owners are still on their trial, so the gate answers 409)
    ("GET", "/sites/{site_id}/domain/"): 200,
    ("POST", "/sites/{site_id}/domain/check/"): 409,
    ("POST", "/sites/{site_id}/domain/buy/"): 409,
    ("POST", "/sites/{site_id}/domain/retry/"): 409,
    # copy shared content from the content source store (CP-1)
    ("GET", "/sites/{site_id}/shared-content/"): 200,
    ("POST", "/sites/{site_id}/shared-content/copy/"): 202,
    # billing
    ("GET", "/sites/{site_id}/billing/"): 200,
    ("GET", "/sites/{site_id}/billing/payment/"): 200,
    ("GET", "/sites/{site_id}/billing/usage/"): 200,  # the usage-on world; UsageSwitchTests covers off
    ("GET", "/sites/{site_id}/billing/meters/"): 200,
    ("GET", "/sites/{site_id}/billing/profile/"): 200,
    ("PUT", "/sites/{site_id}/billing/profile/"): 200,
    ("GET", "/sites/{site_id}/billing/statements/"): 200,
    ("GET", "/sites/{site_id}/billing/statements/{number}/"): 200,
    ("GET", "/sites/{site_id}/billing/statements/{number}/pdf/"): 200,
    ("GET", "/sites/{site_id}/billing/invoices/"): 200,
    ("GET", "/sites/{site_id}/billing/invoices/{invoice_id}/copy/"): 200,
    ("POST", "/sites/{site_id}/billing/payments/"): 201,
    # Billing B6: BILLING_REFERRALS_ENABLED is off in this world, so the owner's own site answers 404.
    ("POST", "/sites/{site_id}/billing/pay-with-credit/"): 404,
    ("GET", "/sites/{site_id}/billing/payments/"): 200,
    ("GET", "/sites/{site_id}/billing/payments/{payment_id}/"): 200,
    ("GET", "/sites/{site_id}/billing/payments/{payment_id}/proof/"): 200,
    ("POST", "/sites/{site_id}/billing/reactivate/"): 409,  # nothing is cancelled yet: payment_required
    # sante
    ("GET", "/sites/{site_id}/sante/settings/"): 200,
    ("PATCH", "/sites/{site_id}/sante/settings/"): 200,
    # catalog (one shared catalog: these routes get the foreign-site check only)
    ("GET", "/sites/{site_id}/catalog/products/"): 200,
    # payments
    ("GET", "/sites/{site_id}/payment-methods/"): 200,
    ("PATCH", "/sites/{site_id}/payment-methods/"): 200,
    ("PUT", "/sites/{site_id}/payment-methods/xendit/"): 200,
    ("DELETE", "/sites/{site_id}/payment-methods/xendit/"): 200,
    ("POST", "/sites/{site_id}/payment-methods/accounts/"): 201,
    ("POST", "/sites/{site_id}/payment-methods/accounts/{account_id}/"): 200,
    ("DELETE", "/sites/{site_id}/payment-methods/accounts/{account_id}/"): 200,
    # shop settings (the store owner's free-shipping minimum)
    ("GET", "/sites/{site_id}/shop-settings/"): 200,
    ("PATCH", "/sites/{site_id}/shop-settings/"): 200,
    # pack owner
    ("GET", "/sites/{site_id}/pack/orders/"): 200,
    ("GET", "/sites/{site_id}/pack/journey/"): 200,
    ("GET", "/sites/{site_id}/pack/journey/prospects/"): 200,
    ("GET", "/sites/{site_id}/pack/orders/{order_id}/"): 200,
    ("GET", "/sites/{site_id}/pack/orders/{order_id}/proofs/{proof_id}/"): 200,
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/approve/"): 200,
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/reject/"): 200,
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/shipment/"): 200,
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/shipment/correct/"): 200,
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/delivery/"): 200,
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/return/"): 200,
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/address/"): 200,
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/contact/"): 200,
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/onboarding-link/"): 200,
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/registration-entry/"): 409,  # the fixture order has no registration to enter (wrong_status), never 200 here
    ("GET", "/sites/{site_id}/pack/payment-problems/"): 200,
    ("POST", "/sites/{site_id}/pack/payment-problems/{order_id}/recheck/"): 503,  # no Xendit key in the fixture
    ("POST", "/sites/{site_id}/pack/payment-problems/{order_id}/accept/"): 200,
    ("POST", "/sites/{site_id}/pack/payment-problems/{order_id}/contact/"): 200,
    ("POST", "/sites/{site_id}/pack/payment-problems/{order_id}/close/"): 200,
    ("GET", "/sites/{site_id}/pack/registrations/"): 200,
    ("POST", "/sites/{site_id}/pack/registrations/{member_id}/start/"): 200,
    ("POST", "/sites/{site_id}/pack/registrations/{member_id}/registered/"): 200,
    # activation cards (ClickUp z8uq9n2uth); made-up cards only
    ("POST", "/sites/{site_id}/pack/registrations/{member_id}/card/"): 200,
    ("POST", "/sites/{site_id}/pack/registrations/{member_id}/card/not-working/"): 200,
    ("POST", "/sites/{site_id}/pack/registrations/{member_id}/card/put-back/"): 200,
    ("GET", "/sites/{site_id}/pack/activation-cards/"): 200,
    ("POST", "/sites/{site_id}/pack/activation-cards/load/"): 200,
    ("POST", "/sites/{site_id}/pack/activation-cards/{card_id}/restore/"): 200,
    # shop owner (the Subscriber's product orders; each call gets a fresh order in the state it needs)
    # meta_ads
    ("GET", "/sites/{site_id}/meta/"): 200,
    ("PUT", "/sites/{site_id}/meta/"): 200,
    ("POST", "/sites/{site_id}/meta/test/"): 200,
    ("DELETE", "/sites/{site_id}/meta/token/"): 200,
    # the Site's own SMS phone (SMS-INCLUDED). In this order: the owner pairs, a rotate with no
    # step-up code is refused 400 (the foreign callers never get that far: 404), then switches it off
    ("GET", "/sites/{site_id}/sms-gateway/"): 200,
    ("POST", "/sites/{site_id}/sms-gateway/register/"): 201,
    ("POST", "/sites/{site_id}/sms-gateway/rotate/"): 400,
    ("POST", "/sites/{site_id}/sms-gateway/disable/"): 200,
    # inquiries (the stored channels: website chat and the contact form as email)
    ("GET", "/sites/{site_id}/inquiries/conversations/"): 200,
    ("GET", "/sites/{site_id}/inquiries/conversations/{ref}/"): 200,
    ("POST", "/sites/{site_id}/inquiries/conversations/{ref}/reply/"): 200,
    ("GET", "/sites/{site_id}/inquiries/channels/"): 200,
    ("GET", "/sites/{site_id}/inquiries/unread/"): 200,
    ("PUT", "/sites/{site_id}/inquiries/channels/"): 200,
    # text (SMS) conversations with a store's members (SMS-OWNER); the compose body names a member
    # that does not exist, which answers the same 404 for Ana's own site as for Ben's
    ("GET", "/sites/{site_id}/inquiries/sms/status/"): 200,
    ("POST", "/sites/{site_id}/inquiries/sms/compose/"): 404,
    # quick reply templates (z8uq9mtbu8): each user's own; the id is another site's or missing, so 404 (isolation is
    # tested in apps/inquiries/tests/test_sms_templates.py)
    ("GET", "/sites/{site_id}/inquiries/sms/templates/"): 200,
    ("POST", "/sites/{site_id}/inquiries/sms/templates/"): 201,
    ("PATCH", "/sites/{site_id}/inquiries/sms/templates/{template_id}/"): 404,
    ("DELETE", "/sites/{site_id}/inquiries/sms/templates/{template_id}/"): 404,
    # Email Marketing (z8uq9mrxeg): the switch is off here, so every one answers 404 (isolation is tested in
    # apps/inquiries/tests/test_email_marketing.py)
    ("GET", "/sites/{site_id}/inquiries/email/status/"): 404,
    ("GET", "/sites/{site_id}/inquiries/email/settings/"): 404,
    ("PUT", "/sites/{site_id}/inquiries/email/settings/"): 404,
    ("POST", "/sites/{site_id}/inquiries/email/compose/"): 404,
    # a store's bulk text (STORE-BULK): the switch is off here, so every one answers 404 (the isolation of its
    # batches is tested in apps/inquiries/tests/test_store_bulk.py)
    ("GET", "/sites/{site_id}/inquiries/sms/bulk/status/"): 404,
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/audience/"): 404,
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/preview/"): 404,
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/test/"): 404,
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/batches/"): 404,
    ("GET", "/sites/{site_id}/inquiries/sms/bulk/batches/"): 404,
    ("GET", "/sites/{site_id}/inquiries/sms/bulk/batches/{batch_id}/"): 404,
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/batches/{batch_id}/stop/"): 404,
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/batches/{batch_id}/continue/"): 404,
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/scheduled/"): 404,
    ("GET", "/sites/{site_id}/inquiries/sms/bulk/scheduled/"): 404,
    ("GET", "/sites/{site_id}/inquiries/sms/bulk/scheduled/{batch_id}/"): 404,
    ("PATCH", "/sites/{site_id}/inquiries/sms/bulk/scheduled/{batch_id}/"): 404,
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/scheduled/{batch_id}/cancel/"): 404,
    # a store's bulk and scheduled email (EMAIL-MARKETING BE-B): the switch is off here, so every one answers 404
    # (the isolation of its batches is tested in apps/notifications/tests/test_email_bulk.py)
    ("GET", "/sites/{site_id}/email/bulk/"): 404,
    ("GET", "/sites/{site_id}/email/bulk/status/"): 404,
    ("POST", "/sites/{site_id}/email/bulk/preview/"): 404,
    ("POST", "/sites/{site_id}/email/bulk/create/"): 404,
    ("GET", "/sites/{site_id}/email/bulk/{batch_id}/"): 404,
    ("POST", "/sites/{site_id}/email/bulk/{batch_id}/update/"): 404,
    ("POST", "/sites/{site_id}/email/bulk/{batch_id}/cancel/"): 404,
    ("POST", "/sites/{site_id}/inquiries/conversations/{ref}/read/"): 200,
    ("POST", "/sites/{site_id}/inquiries/bulk-close/"): 200,
    ("POST", "/sites/{site_id}/inquiries/conversations/{ref}/close/"): 200,
    ("POST", "/sites/{site_id}/inquiries/conversations/{ref}/reopen/"): 200,
    # the direct Messenger inbox (needs INQUIRY_MESSENGER_ENABLED and the Meta app values)
    ("GET", "/sites/{site_id}/inquiries/messenger/start/"): 302,
    ("GET", "/sites/{site_id}/inquiries/messenger/connection/"): 200,
    ("DELETE", "/sites/{site_id}/inquiries/messenger/connection/"): 204,
    ("GET", "/sites/{site_id}/inquiries/messenger/latest-post/"): 200,  # the fixture Page has no token
    ("GET", "/sites/{site_id}/inquiries/messenger/pages/"): 410,  # no pick list yet
    ("POST", "/sites/{site_id}/inquiries/messenger/connect/"): 410,
    # Messenger broadcast (needs INQUIRY_MESSENGER_BROADCAST_ENABLED too). The fixture Page has no token, so the
    # list and the confirm answer 409 `page_not_connected`; {broadcast_id} is one that is over (stop: 409)
    ("POST", "/sites/{site_id}/inquiries/messenger/broadcasts/audience/"): 409,
    ("POST", "/sites/{site_id}/inquiries/messenger/broadcasts/"): 409,
    ("POST", "/sites/{site_id}/inquiries/messenger/broadcasts/picture/"): 422,  # a multipart route: no fields here
    ("GET", "/sites/{site_id}/inquiries/messenger/broadcasts/"): 200,
    ("GET", "/sites/{site_id}/inquiries/messenger/broadcasts/latest/"): 200,
    ("GET", "/sites/{site_id}/inquiries/messenger/broadcasts/{broadcast_id}/"): 200,
    ("POST", "/sites/{site_id}/inquiries/messenger/broadcasts/{broadcast_id}/stop/"): 409,
    # scheduled broadcasts: the fixture {broadcast_id} has a time and is still scheduled, so edit and cancel work
    ("GET", "/sites/{site_id}/inquiries/messenger/broadcasts/scheduled/"): 200,
    ("POST", "/sites/{site_id}/inquiries/messenger/broadcasts/scheduled/"): 409,
    ("PATCH", "/sites/{site_id}/inquiries/messenger/broadcasts/scheduled/{broadcast_id}/"): 200,
    ("POST", "/sites/{site_id}/inquiries/messenger/broadcasts/scheduled/picture/"): 422,  # multipart: no fields
    ("POST", "/sites/{site_id}/inquiries/messenger/broadcasts/scheduled/{broadcast_id}/picture/"): 409,  # switch off
    ("POST", "/sites/{site_id}/inquiries/messenger/broadcasts/scheduled/{broadcast_id}/cancel/"): 200,
    # Messenger pictures: the picture switch is off here, so a send answers 409 `pictures_off` on an own site;
    # {image_id} is a stored picture of that site
    ("POST", "/sites/{site_id}/inquiries/conversations/{ref}/reply-image/"): 409,
    ("GET", "/sites/{site_id}/inquiries/messenger/images/{image_id}/"): 200,
    # Facebook comments (needs INQUIRY_COMMENTS_ENABLED too). The fixture Page has no token, so a send
    # is refused as 409 `reconnect` before any call to Meta.
    ("GET", "/sites/{site_id}/inquiries/comments/"): 200,
    ("GET", "/sites/{site_id}/inquiries/comments/status/"): 200,
    ("GET", "/sites/{site_id}/inquiries/comments/{ref}/"): 200,
    ("POST", "/sites/{site_id}/inquiries/comments/{ref}/read/"): 200,
    ("POST", "/sites/{site_id}/inquiries/comments/{ref}/reply/"): 409,
    ("POST", "/sites/{site_id}/inquiries/comments/{ref}/private-reply/"): 409,
    ("POST", "/sites/{site_id}/inquiries/comments/{ref}/hide/"): 409,
    # Facebook comment auto-reply rules (needs INQUIRY_COMMENT_AUTOMATION_ENABLED too). {ref} is a rule's.
    ("GET", "/sites/{site_id}/inquiries/comment-rules/"): 200,
    ("PUT", "/sites/{site_id}/inquiries/comment-rules/automation/"): 200,
    ("GET", "/sites/{site_id}/inquiries/comment-rules/posts/"): 200,
    ("POST", "/sites/{site_id}/inquiries/comment-rules/preview/"): 200,
    ("POST", "/sites/{site_id}/inquiries/comment-rules/"): 201,
    ("GET", "/sites/{site_id}/inquiries/comment-rules/{ref}/"): 200,
    ("PUT", "/sites/{site_id}/inquiries/comment-rules/{ref}/"): 200,
    ("DELETE", "/sites/{site_id}/inquiries/comment-rules/{ref}/"): 200,
    # the store's own contacts (STORE-CONTACTS): the static paths first, so a name is never read as an id
    ("GET", "/sites/{site_id}/contacts/status/"): 200,
    ("GET", "/sites/{site_id}/contacts/"): 200,
    ("POST", "/sites/{site_id}/contacts/"): 201,
    ("GET", "/sites/{site_id}/contacts/groups/"): 200,
    ("POST", "/sites/{site_id}/contacts/groups/"): 201,
    ("POST", "/sites/{site_id}/contacts/upload/check/"): 200,
    ("POST", "/sites/{site_id}/contacts/upload/save/"): 201,
    ("GET", "/sites/{site_id}/contacts/{contact_id}/"): 200,
    ("PATCH", "/sites/{site_id}/contacts/{contact_id}/"): 200,
    ("DELETE", "/sites/{site_id}/contacts/{contact_id}/"): 403,  # the fixture contact has a Legacy invite: the owner sets it inactive, never deletes it
    ("PATCH", "/sites/{site_id}/contacts/groups/{group_id}/"): 200,
    ("DELETE", "/sites/{site_id}/contacts/groups/{group_id}/"): 204,
    ("GET", "/sites/{site_id}/contacts/{contact_id}/main-group/"): 200,
    # last: a cancelled trial is Billing-only, so every route called after it would answer 403
    ("POST", "/sites/{site_id}/billing/cancel/"): 200,
}
APP_PREFIXES = [
    ("/sites/{site_id}/billing/", "billing"), ("/sites/{site_id}/sante/", "sante"),
    ("/sites/{site_id}/catalog/", "catalog"), ("/sites/{site_id}/payment-methods/", "payments"),
    ("/sites/{site_id}/shop-settings/", "shop_settings"),
    ("/sites/{site_id}/pack/", "pack_owner"), ("/sites/{site_id}/meta/", "meta_ads"),
    ("/sites/{site_id}/sms-gateway/", "sms_line"),
    ("/sites/{site_id}/inquiries/", "inquiries"),
    ("/sites/{site_id}/email/", "email_bulk"),
    ("/sites/{site_id}/member-notices/", "member_notices"),
    ("/sites/{site_id}/product-articles/", "education"),
    ("/sites/{site_id}/pim/", "pim"),
    ("/sites/{site_id}/training/", "training"),
    ("/sites/{site_id}/media/", "media"),
    ("/sites/{site_id}/domain/", "domains"),
    ("/sites/{site_id}/shared-content/", "shared_content"),
    ("/sites/{site_id}/contacts/", "contacts"),
]


def app_of(template):
    for prefix, app in APP_PREFIXES:
        if template.startswith(prefix):
            return app
    return "sites"


def urlconf_routes():
    """(method, path template) for every route mounted on the API under a {site_id}."""
    from config.api import api

    routes = []
    for prefix, router in api._routers:
        for path, view in router.path_operations.items():
            if "{site_id}" in prefix + path:
                for operation in view.operations:
                    routes.extend((method, prefix + path) for method in operation.methods)
    return routes


def row_snapshot():
    """Every row of every model of this project, in primary key order."""
    snap = {}
    for model in django_apps.get_models():
        if model.__module__.startswith("apps."):
            snap[model._meta.label] = list(model.objects.order_by("pk").values())
    return snap


def child_variants(template, own, foreign):
    """Every way to fill a route's child placeholders with at least one id of the other site."""
    holes = [name for name in MISSING_CHILD if "{%s}" % name in template and name != "product_id"]
    for picks in itertools.product((False, True), repeat=len(holes)):
        if any(picks):
            yield {**own, **{name: foreign[name] for name, use in zip(holes, picks) if use}}


@override_settings(
    STORE_CONTACTS_ENABLED=True, SANTE_AUTO_GROUPS_ENABLED=True, BILLING_ENABLED=True, SANTE_SETTINGS_ENABLED=True, SANTE_CATALOG_ENABLED=True,
    PAYMENT_METHODS_ENABLED=True, PACK_ENABLED=True, META_EVENTS_ENABLED=True,
    BILLING_USAGE_ENABLED=True, SHOP_ENABLED=True, BILLING_INVOICE_REGISTER_ENABLED=True,
    MEMBERS_ENABLED=True, PACK_SHIPPING_ENABLED=True, BILLING_STATEMENTS_ENABLED=True,
    META_CREDENTIALS_KEY=KEY, INQUIRIES_ENABLED=True, INQUIRIES_CREDENTIALS_KEY=inquiries_base.KEY,
    INQUIRY_SMS_ENABLED=True, SMS_GATEWAY_ENABLED=True, SMS_SITE_LINES_ENABLED=True,
    INQUIRY_MESSENGER_ENABLED=True, META_MESSENGER_APP_ID="123456", META_MESSENGER_APP_SECRET="test-secret",
    MESSENGER_VERIFY_TOKEN="test-verify", INQUIRY_COMMENTS_ENABLED=True, INQUIRY_COMMENT_AUTOMATION_ENABLED=True,
    INQUIRY_MESSENGER_BROADCAST_ENABLED=True,
    ACTIVATION_CARDS_ENABLED=True, XENDIT_ENABLED=True, XENDIT_FAKE=True, DOMAINS_ENABLED=True, DEBUG=True, PAYMENT_CREDENTIALS_KEY=Fernet.generate_key().decode(),
)
class TwoOwnersTestCase(SitesApiTestCase):
    """Ana (self.client, self.site) and Ben (self.ben, self.ben_site), each with a Santé site and
    a subscription. Ben also has a child of every kind: an order with its proof, a payment
    account, a billing payment with its proof and Meta settings."""

    def setUp(self):
        super().setUp()
        on = transfers_on()
        self.proof_store = on.__enter__()
        self.addCleanup(on.__exit__, None, None, None)
        self.private_dir = use_local_private_store(self)
        self.media = FakeMedia().__enter__()
        self.addCleanup(self.media.__exit__, None, None, None)
        self.media_store = FakeStore().__enter__()  # the media library's own store calls
        self.addCleanup(self.media_store.__exit__, None, None, None)
        self.meta = FakeMeta().__enter__()
        self.addCleanup(self.meta.__exit__, None, None, None)
        self.bunny = FakeBunny().__enter__()  # each store's own Stream library, no real call
        self.addCleanup(self.bunny.__exit__, None, None, None)
        usage_on = mock.patch.object(plan, "STORAGE_METERED", True)  # usage is shown only when metered
        usage_on.start()
        self.addCleanup(usage_on.stop)
        self.scan_store = MemoryScanStore()
        for name in ("save", "read", "discard"):
            patcher = mock.patch(f"apps.invoices.scans.{name}", side_effect=getattr(self.scan_store, name))
            patcher.start()
            self.addCleanup(patcher.stop)
        real_read = private_files.read
        stored_pdf = mock.patch.object(
            private_files, "read",  # every statement here holds these bytes; any other key is read as before
            side_effect=lambda key: PDF_BYTES if key.startswith("statements/pdf/") else real_read(key),
        )
        stored_pdf.start()
        self.addCleanup(stored_pdf.stop)
        self.site_id = self.create_site()["id"]
        self.site = Site.objects.get(public_id=self.site_id)
        # The Legacy Distributor routes answer only the one allowed store (LEGACY-DISTRIBUTOR-OWNER-ONLY): Ana's
        # site plays that store here; Ben's site is any other store and gets the plain 404 there.
        legacy_only_ana = override_settings(LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID=self.site_id)
        legacy_only_ana.enable()
        self.addCleanup(legacy_only_ana.disable)
        self.ben = self.other_client()
        self.ben_site_id = self.create_site(
            client=self.ben, subdomain="bens-store", display_name="Ben's"
        )["id"]
        self.ben_site = Site.objects.get(public_id=self.ben_site_id)
        set_library(self.site, 111, "ANA")
        set_library(self.ben_site, 222, "BEN")
        designate(self.site)  # Ana's site owns the one shared catalog
        self.invoice_ids = {
            site.pk: self.make_invoice_copy(site) for site in (self.site, self.ben_site)
        }
        # one issued statement per site (and Ben's profile, so a leaked profile would show)
        self.statement_numbers = {
            site.pk: issue_for(site, n).number for n, site in enumerate((self.site, self.ben_site), start=1)
        }
        BillingProfile.objects.create(site=self.ben_site, **PROFILE)
        self.product = make_product()
        self.creates = 0
        self.ben_ids = self.make_children(self.ben_site, payment=True, reg_status="in_registration")
        self.ben_shop_ids = self.make_children(self.ben_site, shop=True)
        configure(self.ben_site)
        # Ben's cards: one held for his buyer (the foreign id of the card routes) and one not working
        ben_reg = SanteRegistration.objects.get(site=self.ben_site, member__public_id=self.ben_ids["member_id"])
        self.make_card(self.ben_site, status="held", registration=ben_reg)
        self.ben_ids["card_id"] = self.make_card(self.ben_site, status="not_working")
        self.ben_shop_ids["card_id"] = self.ben_ids["card_id"]
        self.ana_chat = inquiries_base.make_stored(self.site)
        self.ben_chat = inquiries_base.make_stored(self.ben_site, ref=BEN_WC_REF, name="Ben's Visitor")
        self.ana_comment = self.make_comment(self.site, "100000000000001")
        self.ben_comment = self.make_comment(self.ben_site, "100000000000002")
        self.ben_rule = InquiryCommentRule.objects.create(site=self.ben_site, public_text="{Hi|Hello} {name}")
        # a stop, or an edit or cancel of the schedule, that got through would show (409 or 200, not 404)
        ben_broadcast = self.make_broadcast(self.ben_site, state="waiting", scheduled_at=timezone.now())
        for ids in (self.ben_ids, self.ben_shop_ids):
            ids["ref"] = BEN_WC_REF
            ids["broadcast_id"] = ben_broadcast
        ben_image = self.make_image(self.ben_site)
        for ids in (self.ben_ids, self.ben_shop_ids):
            ids["image_id"] = ben_image
        mail.outbox.clear()
        self.meta.requests.clear()

    # children ---------------------------------------------------------------
    def make_comment(self, site, page_id):
        """A Facebook comment of this site on a Page with no token (so a send is refused, never made)."""
        connection = InquiryConnection.objects.create(
            site=site, provider="messenger", status="active", external_page_id=page_id)
        post = InquiryPost.objects.create(site=site, connection=connection, external_id=f"{page_id}_1")
        return InquiryComment.objects.create(
            site=site, connection=connection, post=post, external_id=f"{page_id}_2", parent_external_id=post.external_id,
            author_name="Fixture commenter", text="Fixture comment",
        )

    def make_image(self, site):
        """A stored Messenger picture of this site, with its file."""
        key = private_files.save(f"inquiries/messenger-images/site-{site.pk}", b"\x89PNG fixture", "image/png")
        return InquiryMessageImage.objects.create(
            site=site, storage_key=key, content_type="image/png", size=12, width=1, height=1).public_id

    def make_broadcast(self, site, state="finished", scheduled_at=None):
        self.creates += 1
        return InquiryBroadcast.objects.create(
            site=site, created_by=site.account, page_id="100000000000001", request_id=f"fixture-bc-{self.creates}",
            text="Fixture broadcast", state=state, scheduled_at=scheduled_at,
        ).public_id

    def make_invoice_copy(self, site):
        """A paid sale of this site with a verified invoice scan: the id of its register item. The item is
        written directly, so the subscription itself is not touched."""
        item = make_item(Subscription.objects.get(site=site), site_public_id=site.public_id)
        staff = make_staff("finance")
        book = make_book(series=f"S{site.pk}")
        invoice = invoice_services.record_invoice(staff, {
            "item": item.public_id, "series": book.series, "serial_from": book.serial_from,
            "serial_number": 1, "issued_on": item.sale_date.isoformat(), "sale_type": "cash",
            "buyer_name": "Fixture Buyer", "description": "Paper",
            "service_start": "2026-12-01", "service_end": "2026-12-31",
            "total_sales_centavos": item.total_centavos,
        })
        scan = invoice_services.upload_scan(staff, invoice.public_id, JPEG + b"scan" + bytes([site.pk % 250]))
        invoice_services.verify_scan(staff, scan.public_id)
        return item.public_id

    def make_training(self, site):
        """A course with a module and a lesson, and a live training, of this site."""
        self.creates += 1
        course = Course.objects.create(site=site, title="Fixture course", slug=f"fixture-{self.creates}")
        module = Module.objects.create(course=course, title="Fixture module")
        lesson = Lesson.objects.create(module=module, title="Fixture lesson")
        live = LiveTraining.objects.create(site=site, title="Fixture live", starts_at=timezone.now())
        return {
            "course_id": course.public_id, "module_id": module.public_id,
            "lesson_id": lesson.public_id, "live_id": live.public_id,
        }

    def make_store_contacts(self, site):
        """A contact and a group of this site's own store contacts."""
        self.creates += 1
        group = ContactGroup.objects.create(owner_kind="site", site=site, name=f"Fixture group {self.creates}")
        contact = Contact.objects.create(
            owner_kind="site", site=site, first_name="Fixture", mobile=f"+639170{self.creates:06d}",
            created_by_account=site.account,
        )
        # an unclaimed Santé invite with the contact's mobile, so the contact's main-group route has a Legacy person to find
        DistributorInvite.objects.create(site=site, username=f"contact{self.creates}", mobile=contact.mobile)
        return {"contact_id": contact.public_id, "group_id": group.public_id}

    def make_invite(self, site):
        self.creates += 1
        return DistributorInvite.objects.create(
            site=site, username=f"fixture{self.creates}", mobile=f"+639178{self.creates:06d}").public_id

    def make_media(self, site, video=False):
        """A media asset of this site: a published image with its file, or (video=True) a draft
        video with its poster and no video file yet."""
        self.creates += 1
        if video:
            asset = MediaAsset.objects.create(
                site=site, title="Fixture video", asset_type="video",
                poster_key=f"media-library/{site.public_id}/poster-{self.creates}.png",
            )
        else:
            asset = MediaAsset.objects.create(
                site=site, title="Fixture image", asset_type="image", published_at=timezone.now(),
                file_key=f"media-library/{site.public_id}/image-{self.creates}.png",
            )
        return {"asset_id": asset.public_id}

    def make_children(self, site, payment=False, shop=False, shop_status=SHOP.PENDING_REVIEW,
                      shop_shipped=False, pack_status=PACK.PENDING_REVIEW, pack_shipped=False, reg_status=None,
                      pack_address=True):
        """A shop order has its own ids: with shop=True order_id and proof_id name it, not the pack's."""
        review_id = MISSING_CHILD["review_id"]
        if shop:
            order, proof = make_shop_order(site, status=shop_status, shipped=shop_shipped)
            review_id = ProductReview.objects.create(
                site=site, order=order, order_line=order.lines.get(), product_id="prod_x", rating=5,
                body="Fixture review", display_name="Maria S.",
            ).public_id
        else:
            order, proof = make_order(site, status=pack_status, shipped=pack_shipped, address=pack_address, form=not reg_status)
            if reg_status:  # the member's Santé registration, for the pack registration routes
                SanteRegistration.objects.create(
                    site=site, member=order.member, pack_order=order, status=reg_status,
                )
        ids = {
            **MISSING_CHILD, "category": "barley",
            "order_id": order.public_id,
            "proof_id": proof.public_id,
            "review_id": review_id,
            "account_id": SitePaymentAccount.objects.filter(site=site).order_by("-pk").first().public_id,
            "product_id": self.product.public_id,
            "member_id": order.member.public_id if not shop else MISSING_CHILD["member_id"],
            "notice_id": MemberNotice.objects.create(site=site, kind="promo", title="Fixture").public_id,
            "article_id": self.make_article(site),
            "invite_id": self.make_invite(site),
            **self.make_training(site),
            **self.make_media(site),
            **self.make_store_contacts(site),
            "invoice_id": self.invoice_ids[site.pk],
            "number": self.statement_numbers[site.pk],
        }
        if payment:
            ids["payment_id"] = submit(
                Subscription.objects.get(site=site), timezone.now(), content=JPEG
            ).public_id
        return ids

    def make_card(self, site, **fields):
        """A made-up activation card of this site; its public id."""
        self.cards_made = getattr(self, "cards_made", 0) + 1
        return ActivationCard.objects.create(
            site=site, id_number=f"TEST-{self.cards_made:04d}", list_order=self.cards_made,
            pin_encrypted=payment_crypto.encrypt("TESTPIN"), **fields,
        ).public_id

    def make_article(self, site):
        return ProductArticle.objects.create(site=site, product=self.product, title="Fixture").public_id

    def own_ids(self, template):
        """Children of Ana's site for the placeholders this route has. An order is made anew each
        time because approve and reject use it up; a payment is whatever Ana last sent."""
        ids = {**MISSING_CHILD, "category": "barley", "product_id": self.product.public_id}
        if "/shop/orders/{order_id}" in template:
            ids.update(self.make_children(
                self.site, shop=True,
                shop_status=SHOP.VERIFIED if template.endswith(("/ship/", "/deliver/")) else SHOP.PENDING_REVIEW,
                shop_shipped=template.endswith("/deliver/"),
            ))
        elif "{review_id}" in template:
            ids["review_id"] = self.make_children(self.site, shop=True)["review_id"]
        elif "/pack/payment-problems/{order_id}" in template:  # a Xendit order held for review, made anew
            from apps.pack.tests.test_payment_problems import problem_order

            ids.update(self.make_children(self.site))
            ids["order_id"] = problem_order(
                self.site, PACK.CASE_CONTACT if template.endswith("/contact/") else PACK.CASE_AMOUNT
            ).public_id
        elif "{order_id}" in template:
            ids.update(self.make_children(
                self.site,
                pack_status=PACK.VERIFIED if template.endswith(("/shipment/", "/shipment/correct/", "/delivery/", "/return/", "/address/", "/onboarding-link/")) else PACK.PENDING_REVIEW,
                pack_shipped=template.endswith(("/shipment/correct/", "/delivery/", "/return/")),
                pack_address=not template.endswith(("/address/", "/onboarding-link/")),  # these routes need an order without one
            ))
            if template.endswith("/onboarding-link/"):  # a paid order whose buyer has not finished onboarding
                from apps.members.models import Member
                Member.objects.filter(public_id=ids["member_id"]).update(
                    mobile_state="pending", email_state="pending", source="onboarding")
        elif "/pack/registrations/{member_id}" in template:
            ids.update(self.make_children(
                self.site, pack_status=PACK.VERIFIED,
                reg_status="ready_to_register" if template.endswith("/start/") else "in_registration",
            ))
            if "/card/" in template:  # a free card to get; a held one to set aside or put back
                reg = SanteRegistration.objects.get(site=self.site, member__public_id=ids["member_id"])
                self.make_card(self.site)
                if not template.endswith("/card/"):
                    ids["card_id"] = self.make_card(self.site, status="held", registration=reg)
        elif template.endswith("/restore/") and "/activation-cards/" in template:
            ids["card_id"] = self.make_card(self.site, status="not_working")
        elif "{member_id}" in template:
            ids.update(self.make_children(self.site))
        elif "{account_id}" in template:
            ids["account_id"] = make_payment_account(self.site).public_id
        if "{invite_id}" in template:  # made anew: a rank change is not undone by the next call
            ids["invite_id"] = self.make_invite(self.site)
        if "{notice_id}" in template:  # made anew: the delete uses it up
            ids["notice_id"] = MemberNotice.objects.create(site=self.site, kind="promo", title="Fixture").public_id
        if "{article_id}" in template:  # made anew: the delete uses it up
            ids["article_id"] = self.make_article(self.site)
        if "/training/" in template:  # made anew: the deletes use them up
            ids.update(self.make_training(self.site))
        if "/contacts/" in template:  # made anew: the deletes use them up
            ids.update(self.make_store_contacts(self.site))
        if "/media/" in template:  # made anew: the delete uses it up, and a video route needs a video
            ids.update(self.make_media(self.site, video="/video/" in template))
        if "{ref}" in template:
            # Ana's website-chat conversation, or her Facebook comment on a comments route
            if "/comment-rules/" in template:  # made anew: the delete uses it up
                ids["ref"] = InquiryCommentRule.objects.create(site=self.site, public_text="{Hi|Hello} {name}").ref
            else:
                ids["ref"] = self.ana_comment.ref if "/comments/" in template else inquiries_base.WC_REF
        if "{batch_id}" in template:
            ids["batch_id"] = "sbk_" + "0" * 20
        if "{broadcast_id}" in template:
            later = "/broadcasts/scheduled/" in template
            ids["broadcast_id"] = self.make_broadcast(
                self.site, state="scheduled" if later else "finished",
                scheduled_at=timezone.now() + timedelta(days=1) if later else None)
        if "{image_id}" in template:
            ids["image_id"] = self.make_image(self.site)
        if "{invoice_id}" in template:
            ids["invoice_id"] = self.invoice_ids[self.site.pk]
        if "{number}" in template:
            ids["number"] = self.statement_numbers[self.site.pk]
        if "{payment_id}" in template:
            payment = BankTransferPayment.objects.filter(
                subscription__site=self.site
            ).order_by("-pk").first()
            if payment:
                ids["payment_id"] = payment.public_id
        return ids

    def foreign_ids(self, template):
        """Ben's children for the placeholders this route has (a shop route gets his shop order)."""
        ids = self.ben_shop_ids if "/shop/" in template else self.ben_ids
        if "{batch_id}" in template:
            ids = {**ids, "batch_id": "sbk_" + "1" * 20}
        if "{ref}" in template:  # an inquiries route: Ben's website chat, or his Facebook comment
            if "/comment-rules/" in template:
                return {**ids, "ref": self.ben_rule.ref}
            return {**ids, "ref": self.ben_comment.ref if "/comments/" in template else BEN_WC_REF}
        return ids

    # calling a route --------------------------------------------------------
    def call(self, method, template, site_id, ids, client=None):
        """One route, as this client, with these ids filled in. Rate limits start afresh."""
        cache.clear()
        path = "/v1" + template.replace("{site_id}", site_id)
        for name, value in ids.items():
            path = path.replace("{%s}" % name, value)
        client = client or self.client
        if path.endswith("/business-profile/seal/") and method == "POST":
            return client.post(
                path, data={"seal": qr_file(name="seal.png")}, secure=True, HTTP_ORIGIN=ORIGIN
            )
        if path.endswith("/billing/payments/") and method == "POST":
            return client.post(
                path, secure=True, HTTP_ORIGIN=ORIGIN,
                data={"plan": "monthly", "transferred_on": timezone.localdate().isoformat(),
                      "transferred_at": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
                      "transfer_reference": "REF-0001", "sender_bank": "BDO",
                      "sender_first_name": "Ana", "sender_last_name": "Reyes",
                      "sender_account_number": "001234567890", "amount_sent": "499.00",
                      "proof": SimpleUploadedFile("slip.jpg", JPEG, content_type="image/jpeg")},
            )
        if path.endswith("/payment-methods/accounts/") and method == "POST":
            return client.post(path, data=BANK, secure=True, HTTP_ORIGIN=ORIGIN)
        if "/payment-methods/accounts/" in path and method == "POST":
            return client.post(path, data=BANK, secure=True, HTTP_ORIGIN=ORIGIN)
        if "/catalog/" in path and path.endswith("/image/"):
            revision = CatalogProduct.objects.get(pk=self.product.pk).revision
            if method == "POST":
                return client.post(
                    path, data={"file": image_file(), "revision": revision}, secure=True,
                    HTTP_ORIGIN=ORIGIN,
                )
            return client.delete(f"{path}?revision={revision}", secure=True, HTTP_ORIGIN=ORIGIN)
        if "/training/" in path and path.endswith(("/image/", "/thumbnail/")) and method == "POST":
            return client.post(path, data={"file": image_file()}, secure=True, HTTP_ORIGIN=ORIGIN)
        if "/training/" in path and "/video/" in path:  # the Stream routes take no body
            if method == "GET":
                return self.get(path, client=client)
            return self.send(method.lower(), path, None, client=client)
        if "/training/" in path and path.endswith("/reorder/"):
            return self.send("post", path, {"ids": self.reorder_ids(path)}, client=client)
        if path.endswith(("/card/not-working/", "/card/put-back/")):
            card_id = ids.get("card_id", MISSING_CHILD["card_id"])
            return self.send("post", path, {"card_id": card_id, "confirm": True}, client=client)
        if "/media/" in path and path.endswith("/image/") and method == "POST":
            return client.post(path, data={"file": image_file()}, secure=True, HTTP_ORIGIN=ORIGIN)
        if "/media/" in path and path.endswith("/image/token/"):
            with override_settings(**RW_SETTINGS):
                return self.send("post", path, {"kind": "file", "content_type": "image/png"}, client=client)
        if "/media/" in path and path.endswith("/image/attach/"):
            site_pid = path.split("/sites/")[1].split("/")[0]
            asset_pid = path.split("/media/")[1].split("/")[0]
            with override_settings(**RW_SETTINGS), mock.patch(HEAD, return_value=("image/png", 5 * 1024 * 1024)):
                return self.send("post", path, {"kind": "file", "url": rw_blob_url(site_pid, asset_pid, "abc.png")}, client=client)
        if "/media/" in path and path.endswith("/video/token/"):
            with override_settings(**RW_SETTINGS):
                return self.send("post", path, None, client=client)
        if "/media/" in path and path.endswith("/video/attach/"):
            site_pid = path.split("/sites/")[1].split("/")[0]
            asset_pid = path.split("/media/")[1].split("/")[0]
            with override_settings(**RW_SETTINGS), mock.patch(HEAD, return_value=("video/mp4", 5 * 1024 * 1024)):
                return self.send("post", path, {"url": rw_blob_url(site_pid, asset_pid)}, client=client)
        if "/media/" in path and path.endswith("/reorder/"):
            site_pid = path.split("/sites/")[1].split("/")[0]
            ids = list(MediaAsset.objects.filter(site__public_id=site_pid).order_by("order", "pk").values_list("public_id", flat=True))
            return self.send("post", path, {"ids": ids}, client=client)
        if "/product-articles/" in path and path.endswith(("/cover/", "/images/")) and method == "POST":
            return client.post(path, data={"file": image_file()}, secure=True, HTTP_ORIGIN=ORIGIN)
        if "/member-notices/" in path and path.endswith("/image/") and method == "POST":
            return client.post(path, data={"file": image_file()}, secure=True, HTTP_ORIGIN=ORIGIN)
        if method == "GET":
            return self.get(path, client=client)
        return self.send(method.lower(), path, self.body_for(method, template), client=client)

    def reorder_ids(self, path):
        """Every sibling the route lists, as stored (the routes refuse a list that misses one)."""
        parts = path.split("/training/")[1].strip("/").split("/")
        if parts[0] == "courses" and len(parts) == 2:
            rows = Course.objects.filter(site__public_id=path.split("/sites/")[1].split("/")[0])
        elif parts[0] == "courses":
            rows = Module.objects.filter(course__public_id=parts[1])
        else:
            rows = Lesson.objects.filter(module__public_id=parts[1])
        return list(rows.order_by("order", "pk").values_list("public_id", flat=True))

    def body_for(self, method, template):
        if template.endswith("/activation-cards/load/"):
            return {"csv": "ID,PIN,Package,Status\nTEST-LOAD,TESTPIN,TEST-PACK,Unused\n", "confirm": True}
        if template.endswith("/restore/") and "/activation-cards/" in template:
            return {"confirm": True}
        if template.endswith("/members/distributors/"):
            self.creates += 1
            return {"username": f"made{self.creates}", "mobile": f"+639179{self.creates:06d}", "first_name": "Made"}
        if template.endswith("/members/distributors/import/"):
            self.creates += 1
            return {"text": f"username,mobile\nimp{self.creates},+639176{self.creates:06d}\n"}
        if template.endswith("/username/"):
            self.creates += 1
            return {"username": f"renamed{self.creates}"}
        if template.endswith("/rank/"):
            return {"rank": "gold_ed"}
        if template.endswith("/members/distributors/{invite_id}/"):
            return {"first_name": "Edited"}
        if "/contacts/" in template:
            self.creates += 1
            number = f"+639171{self.creates:06d}"
            if template.endswith("/upload/check/"):
                return {"text": "Fixture,," + number + "\n"}
            if template.endswith("/upload/save/"):
                return {"text": "Fixture,," + number + "\n", "expected_new": 1}
            if "/groups/" in template:
                return {"name": f"Body group {self.creates}"}
            if method == "PATCH":
                return {"first_name": "Changed"}
            return {"first_name": "Fixture", "mobile": number} if method == "POST" else None
        if template.endswith("/inquiries/bulk-close/"):
            return {"refs": [inquiries_base.WC_REF]}
        if template.endswith("/owner-link/send/"):
            return {"email": "nobody@buyer.test"}
        if template.endswith("/owner-link/verify/"):
            return {"email": "nobody@buyer.test", "code": "000000"}
        if template.endswith("/owner-link/unlink/"):
            return {}
        if template.endswith("/business-profile/"):
            return PROFILE_BODY
        if template == "/sites/{site_id}/":
            return SITE_BODY
        if "/sante/" in template:
            return {"sponsor_id": "TAKEN-1"}
        if "/catalog/" in template:
            self.product.refresh_from_db()
            if "/categories/" in template:
                return {"faq": [{"q": "Is it good?", "a": "Yes."}]}
            if template.endswith("/products/order/"):
                return {"product_ids": list(
                    CatalogProduct.objects.order_by("pk").values_list("public_id", flat=True)
                )}
            if template.endswith("/shipping-preview/"):
                return {"weight_kg": "1.00"}
            if method == "PATCH":
                return {"revision": self.product.revision, "name": self.product.name}
            self.creates += 1
            return {"code": f"FX-NEW-{self.creates}", "name": "Fixture New", "srp_centavos": 9999,
                    "earnings_rate": "0.3500"}
        if "/product-articles/" in template:
            if method == "POST":
                return {"product_id": self.product.public_id, "title": "Fixture article"}
            return {"title": "Changed"} if method == "PATCH" else None
        if "/member-notices/" in template:
            if method == "POST":
                return {"kind": "announcement", "title": "Fixture notice"}
            return {"title": "Changed"} if method == "PATCH" else None
        if "/shared-content/" in template:
            return {"kind": "course", "all": True} if method == "POST" else None
        if "/media/" in template:
            if method == "POST" and template.endswith("/media/"):
                return {"title": "Fixture media", "asset_type": "image"}
            if template.endswith("/publish/"):
                return {}
            return {"title": "Changed"} if method == "PATCH" else None
        if "/training/" in template:
            if template.endswith("/live/"):
                return {"title": "Fixture live", "starts_at": "2026-12-01T10:00:00+08:00"}
            if method == "POST":
                return {"title": "Fixture"}
            return {"title": "Changed"} if method == "PATCH" else None
        if "/domain/" in template:
            return {"name": "brand.com"} if template.endswith(("/check/", "/buy/")) else None
        if template.endswith("/billing/profile/"):
            return {**PROFILE, "company_name": "Fixture Co"}
        if template.endswith("/payment-methods/"):
            return {"direct_enabled": True}
        if template.endswith("/shop-settings/"):
            return {"free_shipping_minimum_centavos": 150000}
        if template.endswith("/payment-methods/xendit/") and method == "PUT":
            return {"api_key": "xnd_development_fixturekey", "webhook_token": "fixture-token"}
        if "/shop/" in template:
            body = {"state_version": 1}
            if template.endswith("/cancel/"):
                body["note"] = "Out of stock"
            if template.endswith("/ship/"):
                body["courier"] = "J&T"
            return body
        if "/pack/payment-problems/" in template:
            body = {"state_version": 1, "reason": "Checked with the buyer."}
            if template.endswith("/contact/"):
                self.creates += 1
                body.update(new_email=f"new-contact-{self.creates}@buyer.test")
            if template.endswith("/close/"):
                body.update(outcome="refunded", xendit_reference="refund-ref-001")
            return body
        if "/pack/" in template:
            body = {"state_version": 1}
            if template.endswith(("/shipment/", "/shipment/correct/")):
                body.update(courier="lbc", tracking_number="LBC123456")
            if template.endswith("/reject/"):
                body["reason_code"] = "proof_unreadable"
            if template.endswith("/address/"):
                body.update(ADD_ADDRESS)
            if template.endswith("/contact/"):
                self.creates += 1
                return {"new_email": f"new-contact-{self.creates}@buyer.test"}  # no state_version; unique per call
            if template.endswith("/registered/"):
                body["sante_member_id"] = "SA-1234567"
                body["without_card"] = True  # no card is held for the fixture's registration
            return body
        if "/meta/" in template and method == "PUT":
            return {"pixel_id": PIXEL, "access_token": TOKEN, "test_event_code": CODE}
        if template.endswith("/inquiries/channels/") and method == "PUT":
            return {"webchat_enabled": True}
        if "/comment-rules/" in template:
            if template.endswith("/automation/"):
                return {"enabled": True}
            if template.endswith("/preview/"):
                return {"template": "{Hi|Hello} {name}", "kind": "public"}
            if method == "POST" or method == "PUT":
                return {"public_text": "{Hi|Hello} {name}!"} if method == "POST" else {"enabled": False}
            return None
        if "/email/bulk/" in template:
            if template.endswith("/preview/"):
                return {"audience": "all"}
            if template.endswith("/create/"):
                return {"subject": "Hello", "text": "Hello", "idempotency_key": "fixture-email-000001"}
            if template.endswith("/update/"):
                return {"text": "Hello"}
            return None
        if "/sms/bulk/" in template:
            if template.endswith("/audience/"):
                return {"audience": "all"}
            if template.endswith("/preview/"):
                return {"text": "Hello"}
            if template.endswith("/test/"):
                return {"text": "Hello", "idempotency_key": "fixture-bulk-000001"}
            if template.endswith("/scheduled/") and method == "POST":
                return {"text": "Hello", "idempotency_key": "fixture-bulk-000002", "scheduled_at": "2030-01-01T10:00:00+08:00"}
            if template.endswith("/scheduled/{batch_id}/") and method == "PATCH":
                return {"text": "Hello"}
            if template.endswith("/batches/") and method == "POST":
                return {"text": "Hello", "idempotency_key": "fixture-bulk-000001", "confirm": True}
            return None
        if template.endswith("/email/compose/"):
            return {"email": "nobody@example.test", "subject": "Hi", "text": "Hello", "idempotency_key": "fixture-mail-000001"}
        if template.endswith("/email/settings/") and method == "PUT":
            return {"from_address": "support@example.test"}
        if template.endswith("/sms/templates/") and method == "POST":
            return {"shortcut": "fixture", "message": "Hello"}
        if template.endswith("/sms/templates/{template_id}/") and method == "PATCH":
            return {"message": "Hello"}
        if template.endswith("/sms/compose/"):
            return {"member_id": "mb_missing", "text": "Hello", "idempotency_key": "fixture-sms-000001"}
        if template.endswith("/messenger/broadcasts/scheduled/") and method == "POST":
            return {"request_id": "fixture-sch-000001", "scheduled_at": (timezone.now() + timedelta(days=1)).isoformat(), "text": "Hello"}
        if template.endswith("/messenger/broadcasts/scheduled/{broadcast_id}/") and method == "PATCH":
            return {"text": "Hello"}
        if template.endswith("/messenger/broadcasts/"):
            return {"list_id": "0" * 32, "request_id": "fixture-bc-000001", "text": "Hello", "all_except": []}
        if template.endswith("/messenger/connect/"):
            return {"page_id": "100000000000001"}
        if template.endswith(("/reply/", "/private-reply/")):
            self.creates += 1
            return {"text": "Fixture reply", "idempotency_key": f"fixture-key-{self.creates:06d}"}
        return None

    # what a refused request must not touch ---------------------------------
    def state(self):
        return {
            "rows": row_snapshot(),
            "private_files": stored_files(self.private_dir),
            "billing_proof_files": sorted(self.proof_store.files),
            "public_media": (sorted(self.media.files), list(self.media.deleted)),
            "media_library_store": (sorted(self.media_store.files), list(self.media_store.deleted)),
            "outbox": [(m.to, m.subject) for m in mail.outbox],
            "meta_requests": len(self.meta.requests),
            "stream_videos": (sorted(self.bunny.videos), list(self.bunny.deleted)),
        }

    def assertUnchanged(self, before, message):
        after = self.state()
        for part in before:
            self.assertEqual(after[part], before[part], f"{message}: {part} changed")
