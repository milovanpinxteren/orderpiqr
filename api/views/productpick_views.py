from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from django.utils.translation import gettext as _
from api.serializers import ProductPickSerializer, ProductPickUpdateSerializer
from integrations.services.intake import code_is_placeholder
from orderpiqrApp.models import ProductPick
from rest_framework import filters
from django.db.models import Avg, Count
from django.db import transaction
from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiExample, OpenApiResponse


@extend_schema_view(
    list=extend_schema(
        summary="List all product picks",
        description="""
        Retrieve a list of all product picks for pick lists belonging to the authenticated user's customer.

        **Search:** Use the `?search=` query parameter to filter by product description or code.

        **Filtering:**
        - `?picklist=1` - Filter by pick list ID
        - `?product=123` - Filter by product ID
        - `?successful=true` - Only successful picks
        - `?successful=false` - Only failed picks
        - `?outcome=pending|picked|short|lost` - Filter by recorded outcome

        **Ordering:**
        - `?ordering=product__location` - Sort by product location (useful for picking order)
        - `?ordering=-successful` - Sort by success status

        Product picks represent individual products within a pick list.
        """
    ),
    retrieve=extend_schema(
        summary="Get product pick details",
        description="Retrieve details of a specific product pick with full product information."
    ),
    create=extend_schema(
        summary="Create a product pick",
        description="""
        Create a new product pick entry.

        **Note:** Product picks are typically created automatically when an order is claimed
        from the queue. Use this endpoint for manual adjustments or ad-hoc picking.
        """
    ),
    update=extend_schema(
        summary="Update a product pick",
        description="Update product pick details, such as marking it as successful or recording notes."
    ),
    partial_update=extend_schema(
        summary="Partially update a product pick",
        description="Update specific fields of a product pick (e.g., mark as successful)."
    ),
    destroy=extend_schema(
        summary="Delete a product pick",
        description="**Not allowed.** Product picks cannot be deleted to maintain audit trails."
    ),
)
@extend_schema(
    tags=["productpicks"],
    examples=[
        OpenApiExample(
            name="ProductPick Example",
            description="A product pick entry within a pick list",
            value={
                "picklist": 1,
                "product": 123,
                "quantity": 1,
                "successful": True,
                "notes": ""
            },
            request_only=True
        )
    ]
)
class ProductPickViewSet(viewsets.ModelViewSet):
    queryset = ProductPick.objects.none()  # Required for drf-spectacular
    serializer_class = ProductPickSerializer
    permission_classes = [IsAuthenticated]
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['product__description', 'product__code']
    ordering_fields = ['product__code', 'product__location', 'successful', 'quantity']
    ordering = ['product__location']

    def get_queryset(self):
        queryset = ProductPick.objects.filter(
            picklist__customer=self.request.user.userprofile.customer
        ).select_related('product', 'picklist')

        # Manual filtering
        picklist_id = self.request.query_params.get('picklist')
        if picklist_id:
            queryset = queryset.filter(picklist_id=picklist_id)

        product_id = self.request.query_params.get('product')
        if product_id:
            queryset = queryset.filter(product_id=product_id)

        successful = self.request.query_params.get('successful')
        if successful is not None:
            if successful.lower() == 'true':
                queryset = queryset.filter(successful=True)
            elif successful.lower() == 'false':
                queryset = queryset.filter(successful=False)

        outcome = self.request.query_params.get('outcome')
        if outcome in ProductPick.Outcome.values:
            queryset = queryset.filter(outcome=outcome)

        return queryset

    def destroy(self, request, *args, **kwargs):
        return Response({'detail': _('Delete not allowed.')}, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    @extend_schema(
        summary="Mark pick as successful",
        description="Quick action to mark a product pick as successful.",
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "notes": {"type": "string", "description": "Optional notes"}
                }
            }
        },
        responses={
            200: OpenApiResponse(
                description="Pick marked as successful",
                examples=[
                    OpenApiExample(
                        name="Success Response",
                        value={"status": "ok", "message": "Pick marked as successful"}
                    )
                ]
            )
        }
    )
    @action(detail=True, methods=['post'])
    def success(self, request, pk=None):
        """Mark a product pick as successful."""
        pick = self.get_object()
        pick.outcome = ProductPick.Outcome.PICKED
        pick.short_reason = ''
        # Someone asserting a pick through the API is, by definition, not a
        # barcode scan — the same category as a triple-tap override. Which
        # *kind* of assertion is decided here from the product, never from the
        # caller: a product carrying only a code OrderPiqr invented could not
        # have been scanned by anybody, and counting that against the override
        # rate would blame a picker for the merchant's missing barcodes.
        pick.scan_verified = False
        pick.unverified_reason = (
            ProductPick.UnverifiedReason.NO_SCANNABLE_CODE
            if code_is_placeholder(pick.product)
            else ProductPick.UnverifiedReason.OVERRIDE
        )
        pick.notes = request.data.get('notes', pick.notes)
        pick.save(update_fields=['outcome', 'successful', 'short_reason', 'notes',
                                 'scan_verified', 'unverified_reason'])

        return Response({
            'status': 'ok',
            'message': _('Pick marked as successful')
        })

    @extend_schema(
        summary="Mark pick as failed",
        description="Quick action to mark a product pick as failed.",
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "Short reason slug (not_found, insufficient_stock, damaged, wrong_product, other)"},
                    "notes": {"type": "string", "description": "Reason for failure (recommended)"}
                }
            }
        },
        responses={
            200: OpenApiResponse(
                description="Pick marked as failed",
                examples=[
                    OpenApiExample(
                        name="Success Response",
                        value={"status": "ok", "message": "Pick marked as failed"}
                    )
                ]
            )
        }
    )
    @action(detail=True, methods=['post'])
    def fail(self, request, pk=None):
        """Mark a product pick as failed (declared short)."""
        pick = self.get_object()
        pick.outcome = ProductPick.Outcome.SHORT
        reason = str(request.data.get('reason') or '').strip()
        if reason not in ProductPick.ShortReason.values:
            reason = ProductPick.ShortReason.OTHER
        pick.short_reason = reason
        pick.notes = request.data.get('notes', pick.notes)
        pick.save(update_fields=['outcome', 'successful', 'short_reason', 'notes'])

        return Response({
            'status': 'ok',
            'message': _('Pick marked as failed')
        })

    @extend_schema(
        summary="Bulk update product picks",
        description="""
        Update multiple product picks at once. Useful for batch processing pick results.

        **Request body:**
        ```json
        {
            "picks": [
                {"id": 1, "successful": true},
                {"id": 2, "successful": true},
                {"id": 3, "successful": false, "notes": "Out of stock"}
            ]
        }
        ```
        """,
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "picks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "integer"},
                                "successful": {"type": "boolean"},
                                "notes": {"type": "string"}
                            },
                            "required": ["id", "successful"]
                        }
                    }
                },
                "required": ["picks"]
            }
        },
        responses={
            200: OpenApiResponse(
                description="Picks updated",
                examples=[
                    OpenApiExample(
                        name="Success Response",
                        value={"status": "ok", "updated_count": 3}
                    )
                ]
            )
        }
    )
    @action(detail=False, methods=['post'])
    def bulk_update(self, request):
        """Bulk update multiple product picks."""
        picks_data = request.data.get('picks', [])

        if not picks_data:
            return Response(
                {'detail': 'No picks provided'},
                status=status.HTTP_400_BAD_REQUEST
            )

        customer = request.user.userprofile.customer
        updated_count = 0

        with transaction.atomic():
            for pick_data in picks_data:
                pick_id = pick_data.get('id')
                if not pick_id:
                    continue

                try:
                    pick = ProductPick.objects.get(
                        id=pick_id,
                        picklist__customer=customer
                    )
                    # Legacy writers post `successful`; an explicit outcome wins.
                    outcome = pick_data.get('outcome')
                    if outcome not in ProductPick.Outcome.values:
                        outcome = ProductPick.outcome_from_successful(
                            pick_data.get('successful'))
                    pick.outcome = outcome
                    if outcome == ProductPick.Outcome.SHORT:
                        reason = str(pick_data.get('short_reason') or '').strip()
                        if reason not in ProductPick.ShortReason.values:
                            reason = pick.short_reason or ProductPick.ShortReason.OTHER
                        pick.short_reason = reason
                    else:
                        pick.short_reason = ''
                    if 'notes' in pick_data:
                        pick.notes = pick_data['notes']
                    pick.save()
                    updated_count += 1
                except ProductPick.DoesNotExist:
                    continue

        return Response({
            'status': 'ok',
            'updated_count': updated_count
        })

    @extend_schema(
        summary="Get picks by picklist",
        description="Get all product picks for a specific pick list, sorted by product location for efficient picking.",
        responses={200: ProductPickSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], url_path='by-picklist/(?P<picklist_id>[^/.]+)')
    def by_picklist(self, request, picklist_id=None):
        """Get all product picks for a specific pick list."""
        picks = ProductPick.objects.filter(
            picklist_id=picklist_id,
            picklist__customer=request.user.userprofile.customer
        ).select_related('product').order_by('product__location')

        serializer = ProductPickSerializer(picks, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="Get product pick statistics",
        description="Get statistics about product picks including success rates.",
        responses={
            200: OpenApiResponse(
                description="Product pick statistics",
                examples=[
                    OpenApiExample(
                        name="Statistics Response",
                        value={
                            "total_picks": 1500,
                            "successful": 1450,
                            "failed": 30,
                            "short": 30,
                            "lost": 5,
                            "pending": 20,
                            "success_rate": 98.0,
                            "avg_quantity": 1.2,
                            "problem_products": [
                                {"product_id": 5, "code": "PROD-005", "failure_count": 8}
                            ]
                        }
                    )
                ]
            )
        }
    )
    @action(detail=False, methods=['get'])
    def stats(self, request):
        """Get product pick statistics."""
        customer = request.user.userprofile.customer
        picks = ProductPick.objects.filter(picklist__customer=customer)

        # Recomputed via outcome: `failed` keeps its key but now means
        # "declared short"; lost rows are reported separately, not as failed.
        successful = picks.filter(outcome=ProductPick.Outcome.PICKED).count()
        failed = picks.filter(outcome=ProductPick.Outcome.SHORT).count()
        lost = picks.filter(outcome=ProductPick.Outcome.LOST).count()
        total_completed = successful + failed
        success_rate = round((successful / total_completed * 100) if total_completed > 0 else 0, 1)

        # Products with most failures
        problem_products = picks.filter(outcome=ProductPick.Outcome.SHORT).values(
            'product__product_id', 'product__code', 'product__description'
        ).annotate(
            failure_count=Count('id')
        ).order_by('-failure_count')[:5]

        return Response({
            'total_picks': picks.count(),
            'successful': successful,
            'failed': failed,
            'short': failed,
            'lost': lost,
            'pending': picks.filter(outcome=ProductPick.Outcome.PENDING).count(),
            'success_rate': success_rate,
            'avg_quantity': picks.aggregate(avg=Avg('quantity'))['avg'] or 0,
            'problem_products': [
                {
                    'product_id': p['product__product_id'],
                    'code': p['product__code'],
                    'description': p['product__description'],
                    'failure_count': p['failure_count']
                }
                for p in problem_products
            ]
        })
