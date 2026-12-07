"""
URL configuration for orderpiqr project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.urls import path
from orderpiqrApp.views.main_views import *
from orderpiqrApp.views.queue_views import (
    queue_display,
    queue_display_partial,
    queue_picker,
    queue_picker_partial,
    queue_claim_order,
    picklist_search,
    queue_manage,
    queue_manage_partial,
    queue_add_order,
    queue_remove_order,
    queue_reorder,
    queue_move_order,
    queue_unlock_order,
)
from orderpiqrApp.views.manage_views import (
    dashboard,
    products_list,
    product_create,
    product_edit,
    product_delete,
    products_bulk_action,
    product_inline_edit,
    products_import,
    products_export,
    orders_list,
    orders_bulk_action,
    order_create,
    order_edit,
    order_delete,
    orders_import,
    queue_manage as manage_queue,
    picklists_list,
    picklist_detail,
    picklist_close,
    picklists_bulk_action,
    health_list,
    devices_list,
    device_archive,
    device_restore,
    device_delete,
    devices_bulk_action,
    profile,
    settings_view,
    logout_view,
    inventory_logs_list,
    inventory_logs_export,
    inventory_add_correction,
    inventory_logs_bulk_delete,
)
from orderpiqrApp.views.integration_views import (
    integrations_list,
    integrations_connect_woocommerce,
    integration_toggle,
    integration_disconnect,
    integration_config,
    integration_products,
    integration_resync,
    integration_product_map,
    integration_sync_status,
    api_tokens,
)
from orderpiqrApp.views.inventory_views import (
    inventory_picker,
    inventory_product_search,
    inventory_product_lookup,
    inventory_modify,
)

urlpatterns = [
    path('', index, name='index'),

    # Queue Display (Tablet/PC with QR codes)
    path('queue/display/', queue_display, name='queue_display'),
    path('queue/display/partial/', queue_display_partial, name='queue_display_partial'),

    # Queue Picker (Mobile - tap to select)
    path('queue/', queue_picker, name='queue_picker'),
    path('queue/partial/', queue_picker_partial, name='queue_picker_partial'),
    path('queue/claim/<int:order_id>/', queue_claim_order, name='queue_claim_order'),

    # Picklist search (Mobile - find an order by code when its QR will not scan)
    path('picklist-search/', picklist_search, name='picklist_search'),

    # Queue Management (Admin)
    path('queue/manage/', queue_manage, name='queue_manage'),
    path('queue/manage/partial/', queue_manage_partial, name='queue_manage_partial'),
    path('queue/add/<int:order_id>/', queue_add_order, name='queue_add_order'),
    path('queue/remove/<int:order_id>/', queue_remove_order, name='queue_remove_order'),
    path('queue/unlock/<int:order_id>/', queue_unlock_order, name='queue_unlock_order'),
    path('queue/reorder/', queue_reorder, name='queue_reorder'),
    path('queue/move/<int:order_id>/<str:direction>/', queue_move_order, name='queue_move_order'),

    # Custom Admin Management Interface
    path('manage/', dashboard, name='manage_dashboard'),

    # Products Management
    path('manage/products/', products_list, name='manage_products'),
    path('manage/products/create/', product_create, name='manage_product_create'),
    path('manage/products/<int:product_id>/edit/', product_edit, name='manage_product_edit'),
    path('manage/products/<int:product_id>/delete/', product_delete, name='manage_product_delete'),
    path('manage/products/<int:product_id>/inline-edit/', product_inline_edit, name='manage_product_inline_edit'),
    path('manage/products/bulk-action/', products_bulk_action, name='manage_products_bulk_action'),
    path('manage/products/import/', products_import, name='manage_products_import'),
    path('manage/products/export/', products_export, name='manage_products_export'),

    # Orders Management
    path('manage/orders/', orders_list, name='manage_orders'),
    path('manage/orders/bulk-action/', orders_bulk_action, name='manage_orders_bulk_action'),
    path('manage/orders/create/', order_create, name='manage_order_create'),
    path('manage/orders/<int:order_id>/edit/', order_edit, name='manage_order_edit'),
    path('manage/orders/<int:order_id>/delete/', order_delete, name='manage_order_delete'),
    path('manage/orders/import/', orders_import, name='manage_orders_import'),

    # Queue Management (in new admin)
    path('manage/queue/', manage_queue, name='manage_queue'),

    # Picklists (Read-only)
    path('manage/picklists/', picklists_list, name='manage_picklists'),
    path('manage/picklists/<int:picklist_id>/', picklist_detail, name='manage_picklist_detail'),
    path('manage/picklists/<int:picklist_id>/close/', picklist_close, name='manage_picklist_close'),
    path('manage/picklists/bulk-action/', picklists_bulk_action, name='manage_picklists_bulk_action'),

    # Pick-flow Health
    path('manage/health/', health_list, name='manage_health'),

    # Devices
    path('manage/devices/', devices_list, name='manage_devices'),
    path('manage/devices/<int:device_id>/archive/', device_archive, name='manage_device_archive'),
    path('manage/devices/<int:device_id>/restore/', device_restore, name='manage_device_restore'),
    path('manage/devices/<int:device_id>/delete/', device_delete, name='manage_device_delete'),
    path('manage/devices/bulk-action/', devices_bulk_action, name='manage_devices_bulk_action'),

    # Integrations
    path('manage/integrations/', integrations_list, name='manage_integrations'),
    path('manage/integrations/connect/woocommerce/', integrations_connect_woocommerce,
         name='manage_integrations_connect_woocommerce'),
    path('manage/integrations/<int:connection_id>/toggle/', integration_toggle,
         name='manage_integration_toggle'),
    path('manage/integrations/<int:connection_id>/disconnect/', integration_disconnect,
         name='manage_integration_disconnect'),
    path('manage/integrations/<int:connection_id>/config/', integration_config,
         name='manage_integration_config'),
    path('manage/integrations/<int:connection_id>/products/', integration_products,
         name='manage_integration_products'),
    path('manage/integrations/<int:connection_id>/products/resync/', integration_resync,
         name='manage_integration_resync'),
    path('manage/integrations/<int:connection_id>/products/map/', integration_product_map,
         name='manage_integration_product_map'),
    path('manage/integrations/<int:connection_id>/products/sync-status/',
         integration_sync_status, name='manage_integration_sync_status'),

    # Profile & Settings
    path('manage/profile/', profile, name='manage_profile'),
    path('manage/settings/', settings_view, name='manage_settings'),
    path('manage/settings/api-tokens/', api_tokens, name='manage_api_tokens'),
    path('manage/logout/', logout_view, name='manage_logout'),

    # Inventory Management (Admin)
    path('manage/inventory/', inventory_logs_list, name='manage_inventory_logs'),
    path('manage/inventory/export/', inventory_logs_export, name='manage_inventory_logs_export'),
    path('manage/inventory/correction/', inventory_add_correction, name='manage_inventory_add_correction'),
    path('manage/inventory/bulk-delete/', inventory_logs_bulk_delete, name='manage_inventory_bulk_delete'),

    # Inventory Picker (Mobile)
    path('inventory/', inventory_picker, name='inventory_picker'),
    path('inventory/search/', inventory_product_search, name='inventory_search'),
    path('inventory/lookup/<str:code>/', inventory_product_lookup, name='inventory_lookup'),
    path('inventory/modify/', inventory_modify, name='inventory_modify'),
]
