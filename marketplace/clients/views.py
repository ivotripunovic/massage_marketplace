from decimal import Decimal, InvalidOperation
from functools import cached_property
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.cache import cache
from django.core.paginator import Paginator
from django.shortcuts import redirect
from django.views.generic import ListView, DetailView, FormView
from django.db.models import Avg, Count, OuterRef, Q, Prefetch, Subquery
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_GET

from providers.models import (
    Provider,
    ProviderGalleryImage,
    ProviderPricing,
    Country,
    City,
    ProviderAttributeValue,
    ProviderAttributeDefinition,
    PreferenceGroup,
    PreferenceSubgroup,
    ProviderPreference,
    ProviderPreferenceCustomOption,
    ProviderCustomPreference,
    TourStop,
)
from reviews.models import Review
from clients.tour_search import (
    apply_location_filter,
    attach_tour_stops,
    parse_search_window,
    provider_counts_by,
)

# ---------------------------------------------------------------------------
# Cache keys and TTLs
# ---------------------------------------------------------------------------
PREF_GROUPS_CACHE_KEY = "pref_groups_tree"
PREF_GROUPS_CACHE_TTL = 3600  # 1 hour — invalidated by providers.signals

COUNTRIES_API_CACHE_TTL = 3600  # 1 hour
CITIES_API_CACHE_TTL = 3600  # 1 hour
PROVIDER_COUNT_CACHE_TTL = 60  # 60 s — short TTL, no explicit invalidation needed


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class CachedCountPaginator(Paginator):
    """Paginator that caches the COUNT(*) query for 60 seconds."""

    @cached_property
    def count(self):
        key = f"provider_count:{hash(str(self.object_list.query))}"
        result = cache.get(key)
        if result is None:
            result = self.object_list.count()
            cache.set(key, result, PROVIDER_COUNT_CACHE_TTL)
        return result


@require_GET
def country_search_api(request):
    """Search countries by name or code, or list all countries grouped by continent."""
    query = request.GET.get("q", "").strip()
    list_all = request.GET.get("all", "").strip() == "1"

    if not list_all and len(query) < 1:
        return JsonResponse({"continents": []})

    cache_key = f"api:countries:{query}:{list_all}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    # Provider counts per country (home location + upcoming tour stops)
    provider_counts = provider_counts_by("country")

    # Filter by query if provided
    countries_qs = Country.objects.filter(is_active=True).select_related("continent")
    if query:
        countries_qs = countries_qs.filter(
            Q(name__icontains=query) | Q(code__icontains=query)
        )
    countries_qs = countries_qs.order_by("continent__display_order", "name")

    # Group by continent
    continents = {}
    for c in countries_qs:
        continent_name = c.continent.name
        if continent_name not in continents:
            continents[continent_name] = {
                "name": continent_name,
                "code": c.continent.code,
                "order": c.continent.display_order,
                "countries": [],
            }
        continents[continent_name]["countries"].append(
            {
                "id": c.id,
                "name": c.name,
                "code": c.code,
                "provider_count": provider_counts.get(c.id, 0),
            }
        )

    data = {"continents": sorted(continents.values(), key=lambda x: x["order"])}
    cache.set(cache_key, data, COUNTRIES_API_CACHE_TTL)
    return JsonResponse(data)


@require_GET
def city_search_api(request):
    """List or search cities within a selected country."""
    query = request.GET.get("q", "").strip()
    country_id = request.GET.get("country", "").strip()
    list_all = request.GET.get("all", "").strip() == "1"

    if not country_id:
        return JsonResponse({"results": []})

    try:
        country_id = int(country_id)
    except ValueError:
        return JsonResponse({"results": []})

    cache_key = f"api:cities:{country_id}:{query}:{list_all}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    # Provider counts per city (home location + upcoming tour stops)
    provider_counts = provider_counts_by("city", country_id=country_id)

    cities_qs = City.objects.filter(country_id=country_id).select_related("country")

    if query:
        cities_qs = cities_qs.filter(name__icontains=query)

    cities_qs = cities_qs.order_by(
        "-is_capital", "-is_major_city", "-population", "name"
    )

    if not list_all:
        cities_qs = cities_qs[:20]

    results = [
        {
            "id": c.id,
            "name": c.name,
            "country": c.country.name,
            "is_capital": c.is_capital,
            "is_major_city": c.is_major_city,
            "provider_count": provider_counts.get(c.id, 0),
        }
        for c in cities_qs
    ]

    data = {"results": results}
    cache.set(cache_key, data, CITIES_API_CACHE_TTL)
    return JsonResponse(data)


PREF_GROUPS_FILTER_CACHE_KEY = "pref_groups_filter_v1"


class ProviderDirectoryView(ListView):
    """Public provider directory view - no authentication required."""

    model = Provider
    template_name = "clients/provider_list.html"
    context_object_name = "providers"
    paginate_by = 20
    paginator_class = CachedCountPaginator

    @cached_property
    def search_window(self):
        """Client's requested dates (see clients.tour_search)."""
        return parse_search_window(self.request.GET)

    @cached_property
    def _filter_attribute_definitions(self):
        return list(
            ProviderAttributeDefinition.objects.filter(is_active=True)
            .exclude(data_type=ProviderAttributeDefinition.DATA_TYPE_STRING)
            .order_by("display_order", "name")
        )

    def get_queryset(self):
        """Get all active verified providers with related data."""
        attribute_values_qs = ProviderAttributeValue.objects.select_related(
            "definition"
        ).filter(definition__is_active=True)
        attribute_values_prefetch = Prefetch(
            "attribute_values",
            queryset=attribute_values_qs,
            to_attr="active_attribute_values",
        )
        queryset = (
            Provider.objects.filter(
                subscription_status="active", user__is_email_verified=True
            )
            .select_related("user", "country", "city", "pricing")
            .prefetch_related(attribute_values_prefetch)
            .annotate(
                review_count=Coalesce(
                    Subquery(
                        Review.objects.filter(provider=OuterRef("pk"))
                        .values("provider")
                        .annotate(cnt=Count("id"))
                        .values("cnt")[:1]
                    ),
                    0,
                ),
                avg_rating=Subquery(
                    Review.objects.filter(provider=OuterRef("pk"))
                    .values("provider")
                    .annotate(avg=Avg("category_ratings__rating"))
                    .values("avg")[:1]
                ),
            )
        )

        # Apply filters from query parameters
        country_id = self.request.GET.get("country_id", "").strip()
        city_id = self.request.GET.get("city_id", "").strip()
        keyword = self.request.GET.get("keyword", "").strip()

        # Filter by location: home city/country or a tour stop there.
        # A city implies its country, so it takes precedence.
        queryset = apply_location_filter(
            queryset,
            self.search_window,
            country_id=_int_or_none(country_id),
            city_id=_int_or_none(city_id),
        )

        # Filter by keyword (search in bio, user name)
        if keyword:
            queryset = queryset.filter(
                Q(bio__icontains=keyword)
                | Q(user__first_name__icontains=keyword)
                | Q(user__last_name__icontains=keyword)
            ).distinct()

        # --- Advanced filters ---

        # Price range (filters on pricing__apartment_day_1h)
        price_min = self.request.GET.get("price_min", "").strip()
        price_max = self.request.GET.get("price_max", "").strip()
        if price_min:
            try:
                queryset = queryset.filter(
                    pricing__apartment_day_1h__gte=Decimal(price_min)
                )
            except InvalidOperation:
                pass
        if price_max:
            try:
                queryset = queryset.filter(
                    pricing__apartment_day_1h__lte=Decimal(price_max)
                )
            except InvalidOperation:
                pass

        # Availability
        apartment = self.request.GET.get("apartment", "").strip()
        if apartment == "1":
            queryset = queryset.filter(pricing__apartment_available=True)

        outside = self.request.GET.get("outside", "").strip()
        if outside == "1":
            queryset = queryset.filter(pricing__outside_available=True)

        # Minimum rating (filter on annotated avg_rating subquery)
        min_rating = self.request.GET.get("min_rating", "").strip()
        if min_rating:
            try:
                queryset = queryset.filter(avg_rating__gte=Decimal(min_rating))
            except InvalidOperation:
                pass

        # Has photo
        has_photo = self.request.GET.get("has_photo", "").strip()
        if has_photo == "1":
            queryset = queryset.exclude(Q(photo="") | Q(photo__isnull=True))

        # Preference subgroups (OR semantics — any match)
        pref_ids_raw = self.request.GET.getlist("pref")
        pref_ids = []
        for pid in pref_ids_raw:
            try:
                pref_ids.append(int(pid))
            except (ValueError, TypeError):
                pass
        if pref_ids:
            queryset = queryset.filter(
                preferences__subgroup_id__in=pref_ids,
                preferences__is_checked=True,
            ).distinct()

        # Attribute filters: bool (attr_{id}=1) and int (attr_{id}_min=N)
        for attr_def in self._filter_attribute_definitions:
            if attr_def.data_type == ProviderAttributeDefinition.DATA_TYPE_BOOLEAN:
                val = self.request.GET.get(f"attr_{attr_def.id}", "").strip()
                if val == "1":
                    queryset = queryset.filter(
                        attribute_values__definition_id=attr_def.id,
                        attribute_values__value_text__in=["1", "true", "yes", "on"],
                    ).distinct()
            elif attr_def.data_type == ProviderAttributeDefinition.DATA_TYPE_INTEGER:
                val = self.request.GET.get(f"attr_{attr_def.id}_min", "").strip()
                if val:
                    try:
                        min_int = int(val)
                        # Fetch matching provider IDs in Python (value_text is text)
                        matching_ids = [
                            av.provider_id
                            for av in ProviderAttributeValue.objects.filter(
                                definition_id=attr_def.id,
                                value_text__regex=r"^-?\d+$",
                            )
                            if int(av.value_text) >= min_int
                        ]
                        queryset = queryset.filter(id__in=matching_ids)
                    except (ValueError, TypeError):
                        pass

        # Order by created date (newest first)
        queryset = queryset.order_by("-created_at")

        return queryset

    def get_context_data(self, **kwargs):
        """Add provider stats and filter choices to context."""
        context = super().get_context_data(**kwargs)

        # Build stats from annotated queryset (no extra queries)
        attach_tour_stops(context["providers"])
        providers_with_stats = []
        for provider in context["providers"]:
            card_attributes = []
            for attr in getattr(provider, "active_attribute_values", []):
                definition = attr.definition
                if not definition.show_on_card:
                    continue
                formatted = attr.formatted_value()
                if not formatted:
                    continue
                card_attributes.append(
                    {
                        "name": definition.name,
                        "value": formatted,
                        "order": definition.display_order,
                    }
                )
            card_attributes.sort(key=lambda entry: entry["order"])

            # Build card pricing: prefer apartment (inside), fall back to outside
            card_pricing = None
            try:
                p = provider.pricing
                if p.apartment_available:
                    card_pricing = {
                        "location": "Apartment",
                        "price_1h": p.apartment_day_1h,
                        "price_2h": p.apartment_day_2h,
                        "price_whole": p.apartment_night_whole,
                    }
                elif p.outside_available:
                    card_pricing = {
                        "location": "Outside",
                        "price_1h": p.outside_day_1h,
                        "price_2h": p.outside_day_2h,
                        "price_whole": p.outside_night_whole,
                    }
            except ProviderPricing.DoesNotExist:
                pass

            providers_with_stats.append(
                {
                    "provider": provider,
                    "review_count": provider.review_count,
                    "avg_rating": round(provider.avg_rating, 1)
                    if provider.avg_rating
                    else 0,
                    "card_attributes": card_attributes,
                    "card_pricing": card_pricing,
                }
            )

        context["providers_with_stats"] = providers_with_stats

        # Add filter choices and current values
        context["current_country_id"] = self.request.GET.get("country_id", "")
        context["current_city_id"] = self.request.GET.get("city_id", "")
        # Mirrors get_queryset(): a non-integer city_id is ignored there.
        context["city_filter_applied"] = (
            _int_or_none(context["current_city_id"]) is not None
        )
        context["current_keyword"] = self.request.GET.get("keyword", "")
        window = self.search_window
        context["current_date_from"] = (
            window.date_from.isoformat() if window.dates_given else ""
        )
        context["current_date_to"] = (
            window.date_to.isoformat() if window.dates_given else ""
        )
        context["today"] = timezone.localdate()

        # Get country and city names for display if IDs are set
        if context["current_country_id"]:
            try:
                country = Country.objects.get(pk=int(context["current_country_id"]))
                context["current_country_name"] = country.name
            except (Country.DoesNotExist, ValueError):
                context["current_country_name"] = ""
        else:
            context["current_country_name"] = ""

        if context["current_city_id"]:
            try:
                city = City.objects.get(pk=int(context["current_city_id"]))
                context["current_city_name"] = city.name
            except (City.DoesNotExist, ValueError):
                context["current_city_name"] = ""
        else:
            context["current_city_name"] = ""

        # --- Advanced filter context ---

        # Preference groups for filter sidebar (cached)
        pref_groups_for_filter = cache.get(PREF_GROUPS_FILTER_CACHE_KEY)
        if pref_groups_for_filter is None:
            active_subgroups_qs = PreferenceSubgroup.objects.filter(
                is_active=True
            ).order_by("display_order", "name")
            groups_qs = (
                PreferenceGroup.objects.filter(is_active=True)
                .prefetch_related(
                    Prefetch(
                        "subgroups",
                        queryset=active_subgroups_qs,
                        to_attr="active_subgroups",
                    )
                )
                .order_by("display_order", "name")
            )
            pref_groups_for_filter = [
                {
                    "name": group.name,
                    "subgroups": [
                        {"id": sg.id, "name": sg.name} for sg in group.active_subgroups
                    ],
                }
                for group in groups_qs
            ]
            cache.set(
                PREF_GROUPS_FILTER_CACHE_KEY,
                pref_groups_for_filter,
                PREF_GROUPS_CACHE_TTL,
            )
        context["pref_groups_for_filter"] = pref_groups_for_filter

        # Attribute definitions for filter sidebar
        context["filter_attribute_definitions"] = self._filter_attribute_definitions

        # Current advanced filter values
        context["current_price_min"] = self.request.GET.get("price_min", "")
        context["current_price_max"] = self.request.GET.get("price_max", "")
        context["current_apartment"] = self.request.GET.get("apartment", "")
        context["current_outside"] = self.request.GET.get("outside", "")
        context["current_min_rating"] = self.request.GET.get("min_rating", "")
        context["current_has_photo"] = self.request.GET.get("has_photo", "")

        # Count active advanced filters
        active_filter_count = 0
        if context["current_price_min"]:
            active_filter_count += 1
        if context["current_price_max"]:
            active_filter_count += 1
        if context["current_apartment"] == "1":
            active_filter_count += 1
        if context["current_outside"] == "1":
            active_filter_count += 1
        if context["current_min_rating"]:
            active_filter_count += 1
        if context["current_has_photo"] == "1":
            active_filter_count += 1
        # Pref filter counts as 1 if any pref IDs selected
        pref_ids_raw = self.request.GET.getlist("pref")
        if pref_ids_raw:
            active_filter_count += 1
        # Each distinct attr definition with a value counts as 1
        for attr_def in self._filter_attribute_definitions:
            if attr_def.data_type == ProviderAttributeDefinition.DATA_TYPE_BOOLEAN:
                if self.request.GET.get(f"attr_{attr_def.id}", "") == "1":
                    active_filter_count += 1
            elif attr_def.data_type == ProviderAttributeDefinition.DATA_TYPE_INTEGER:
                if self.request.GET.get(f"attr_{attr_def.id}_min", "").strip():
                    active_filter_count += 1
        # Tour dates live in the sidebar too, so they count and get cleared.
        # Without a location they only label who is away, so don't count them.
        has_location = context["current_country_id"] or context["current_city_id"]
        if window.dates_given and has_location:
            active_filter_count += 1
        context["active_filter_count"] = active_filter_count

        # Base filter params for the Clear link: location + keyword only (no sidebar filters, no dates)
        base_params = {}
        if context["current_country_id"]:
            base_params["country_id"] = context["current_country_id"]
        if context["current_city_id"]:
            base_params["city_id"] = context["current_city_id"]
        if context["current_keyword"]:
            base_params["keyword"] = context["current_keyword"]
        context["base_filter_params"] = urlencode(base_params)

        return context


class ProviderDetailView(DetailView):
    """Public provider detail view - no authentication required."""

    model = Provider
    template_name = "clients/provider_detail.html"
    context_object_name = "provider"
    slug_field = "slug"
    slug_url_kwarg = "slug"

    def get_queryset(self):
        """Only show active verified providers."""
        return Provider.objects.filter(
            subscription_status="active", user__is_email_verified=True
        ).select_related("user", "country", "city", "pricing")

    def get_context_data(self, **kwargs):
        """Add services and reviews to context."""
        context = super().get_context_data(**kwargs)
        provider = context["provider"]

        # Get gallery images
        context["gallery_images"] = ProviderGalleryImage.objects.filter(
            provider=provider
        )

        # Current and upcoming tour stops (docs/PROVIDER_TOURS.md §5)
        tour_stops = list(
            TourStop.objects.filter(provider=provider)
            .upcoming()
            .select_related("city__country")
        )
        context["tour_stops"] = tour_stops
        context["current_tour_stop"] = next(
            (stop for stop in tour_stops if stop.is_current), None
        )

        # Get reviews with category ratings and replies
        reviews = list(
            Review.objects.filter(provider=provider)
            .select_related("client", "reply")
            .prefetch_related("category_ratings__category")
            .order_by("-created_at")
        )
        context["reviews"] = reviews
        context["total_reviews"] = len(reviews)

        # Calculate avg rating from prefetched data (no extra query)
        all_ratings = [
            cr.rating for review in reviews for cr in review.category_ratings.all()
        ]
        context["avg_rating"] = (
            round(sum(all_ratings) / len(all_ratings), 1) if all_ratings else 0
        )

        # Add review form (auth-aware)
        from reviews.forms import ReviewForm, ReviewReplyForm

        user = self.request.user
        context["can_review"] = False
        context["review_message"] = None
        if not user.is_authenticated:
            context["review_message"] = "log_in"
        elif user.user_type != "client":
            context["review_message"] = "clients_only"
        elif any(r.client_id == user.pk for r in reviews):
            context["review_message"] = "already_reviewed"
        else:
            context["can_review"] = True
        context["form"] = ReviewForm()

        # Reply form for the provider
        context["is_owner"] = (
            user.is_authenticated
            and hasattr(user, "provider_profile")
            and user.provider_profile == provider
        )
        context["reply_form"] = ReviewReplyForm()
        context["attribute_values"] = (
            ProviderAttributeValue.objects.select_related("definition")
            .filter(provider=provider, definition__is_active=True)
            .order_by("definition__display_order")
        )

        try:
            context["pricing"] = provider.pricing
        except ProviderPricing.DoesNotExist:
            context["pricing"] = None

        # Build preference display
        context["preference_display"] = self._build_preference_display(provider)
        context["preference_comment"] = provider.preference_comment

        # Map data: prefer provider's cached coords, fall back to city
        map_lat = None
        map_lng = None
        if provider.map_latitude and provider.map_longitude:
            map_lat = float(provider.map_latitude)
            map_lng = float(provider.map_longitude)
        elif provider.city and provider.city.latitude and provider.city.longitude:
            map_lat = float(provider.city.latitude)
            map_lng = float(provider.city.longitude)

        if map_lat is not None:
            context["map_lat"] = map_lat
            context["map_lng"] = map_lng
            # Build location label from already-fetched attribute_values
            parts = []
            for av in context["attribute_values"]:
                if av.definition.name == "District" and av.value_text:
                    parts.append(av.value_text)
                    break
            if provider.city:
                parts.append(provider.city.name)
            if provider.country:
                parts.append(provider.country.name)
            context["map_label"] = ", ".join(parts)

        return context

    def _build_preference_display(self, provider):
        """Build structured preference data for template rendering."""
        # The group/subgroup/option tree is global and changes only when an admin
        # edits preferences.  Cache it as plain dicts; invalidated by
        # providers.signals whenever PreferenceGroup/Subgroup/Option are saved.
        groups_data = cache.get(PREF_GROUPS_CACHE_KEY)
        if groups_data is None:
            groups_qs = (
                PreferenceGroup.objects.filter(is_active=True)
                .prefetch_related("subgroups", "subgroups__options")
                .order_by("display_order", "name")
            )
            groups_data = [
                {
                    "name": group.name,
                    "subgroups": [
                        {
                            "pk": sg.pk,
                            "name": sg.name,
                            "display_order": sg.display_order,
                            "options": [opt.text for opt in sg.options.all()],
                        }
                        for sg in sorted(
                            (s for s in group.subgroups.all() if s.is_active),
                            key=lambda s: (s.display_order, s.name),
                        )
                    ],
                }
                for group in groups_qs
            ]
            cache.set(PREF_GROUPS_CACHE_KEY, groups_data, PREF_GROUPS_CACHE_TTL)

        # Bulk fetch provider-specific data (2 queries, not cacheable per-provider)
        pref_map = {
            pref.subgroup_id: pref.is_checked
            for pref in ProviderPreference.objects.filter(provider=provider)
        }
        custom_map = {}
        for custom in ProviderPreferenceCustomOption.objects.filter(
            provider=provider
        ).order_by("display_order"):
            custom_map.setdefault(custom.subgroup_id, []).append(custom.text)

        result = []
        for group in groups_data:
            subgroups = []
            for sg in group["subgroups"]:
                subgroups.append(
                    {
                        "name": sg["name"],
                        "is_checked": pref_map.get(sg["pk"], False),
                        "predefined_options": sg["options"],
                        "custom_options": custom_map.get(sg["pk"], []),
                    }
                )
            if subgroups:
                result.append({"name": group["name"], "subgroups": subgroups})

        # Append provider's own custom preferences as an "Other" group
        custom_prefs = list(
            ProviderCustomPreference.objects.filter(provider=provider).order_by(
                "display_order", "name"
            )
        )
        if custom_prefs:
            result.append(
                {
                    "name": "Other",
                    "subgroups": [
                        {
                            "name": cp.name,
                            "is_checked": True,
                            "predefined_options": [],
                            "custom_options": [],
                        }
                        for cp in custom_prefs
                    ],
                }
            )

        return result


class ClientRequiredMixin(LoginRequiredMixin):
    """Mixin to require client user type."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        if request.user.user_type != "client":
            messages.error(request, "This page is only available to clients.")
            return redirect("login")
        return super().dispatch(request, *args, **kwargs)


class ClientProfileView(ClientRequiredMixin, FormView):
    """Edit client profile (first_name, last_name)."""

    template_name = "clients/client_profile.html"
    success_url = reverse_lazy("client_profile")

    def get_form_class(self):
        from django import forms

        class _Form(forms.Form):
            first_name = forms.CharField(max_length=150, required=False)
            last_name = forms.CharField(max_length=150, required=False)

        return _Form

    def get_initial(self):
        return {
            "first_name": self.request.user.first_name,
            "last_name": self.request.user.last_name,
        }

    def form_valid(self, form):
        user = self.request.user
        user.first_name = form.cleaned_data["first_name"]
        user.last_name = form.cleaned_data["last_name"]
        user.save(update_fields=["first_name", "last_name"])
        messages.success(self.request, "Profile updated successfully.")
        return super().form_valid(form)


class ClientReviewsView(ClientRequiredMixin, ListView):
    """List reviews written by the current client."""

    template_name = "clients/client_reviews.html"
    context_object_name = "reviews"
    paginate_by = 10

    def get_queryset(self):
        return (
            Review.objects.filter(client=self.request.user)
            .select_related("provider__user")
            .prefetch_related("category_ratings__category", "reply")
            .order_by("-created_at")
        )
