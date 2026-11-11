from rest_framework import mixins, viewsets

from discovery.models import DiscoveredURL, SeedSource
from fetcher.models import ExtractionRule, ParsedArticle

from api.serializers import (
    DiscoveredURLSerializer,
    ExtractionRuleSerializer,
    ParsedArticleSerializer,
    SeedSourceSerializer,
)


class SeedSourceViewSet(viewsets.ModelViewSet):
    queryset = SeedSource.objects.all()
    serializer_class = SeedSourceSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        is_active = self.request.query_params.get("is_active")
        if is_active is not None:
            qs = qs.filter(is_active=is_active.lower() in ("true", "1", "yes"))
        return qs


class DiscoveredURLViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = DiscoveredURL.objects.select_related("seed")
    serializer_class = DiscoveredURLSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        seed_id = self.request.query_params.get("seed")
        status = self.request.query_params.get("status")
        if seed_id:
            qs = qs.filter(seed_id=seed_id)
        if status:
            qs = qs.filter(status=status)
        return qs


class ParsedArticleViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ParsedArticle.objects.select_related(
        "fetched_page__discovered_url"
    )
    serializer_class = ParsedArticleSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        source_domain = self.request.query_params.get("source_domain")
        language = self.request.query_params.get("language")
        is_dup = self.request.query_params.get("is_duplicate")
        if source_domain:
            qs = qs.filter(source_domain=source_domain)
        if language:
            qs = qs.filter(language=language)
        if is_dup is not None:
            qs = qs.filter(is_duplicate=is_dup.lower() in ("true", "1", "yes"))
        return qs


class ExtractionRuleViewSet(viewsets.ModelViewSet):
    queryset = ExtractionRule.objects.select_related("seed")
    serializer_class = ExtractionRuleSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        seed_id = self.request.query_params.get("seed")
        domain = self.request.query_params.get("domain")
        is_active = self.request.query_params.get("is_active")
        if seed_id:
            qs = qs.filter(seed_id=seed_id)
        if domain:
            qs = qs.filter(domain=domain)
        if is_active is not None:
            qs = qs.filter(is_active=is_active.lower() in ("true", "1", "yes"))
        return qs
