# Writing UDFs

> [!NOTE]
> This page is an earlier draft kept for reference. The walkthrough below is an
> illustrative teaching example; the registration snippets have been updated to
> this repository's current plugin surface. The shipped plugin UDFs live in
> `skywatch_plugins/src/udfs/` and follow the contracts in
> [skywatch_plugins/src/udfs/AGENTS.md](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/udfs/AGENTS.md).
> The current rule-writing guide is [docs/rules.md](../../rules.md), and its
> companion draft is [Writing Rules](WRITING_RULES.md).

Since Osprey rules are written in SML, you may find yourself wanting to write some rule logic that doesn't work very well - or simply isn't possible - with the existing functions that are provided to you. For example, maybe you want to make an external API request, or perhaps you want to look up the DNS records for a given domain. Or, perhaps you have some complex string parsing that you want to write that would be very complicated to implement.

This is where UDFs (user-defined functions) come into play. Every function in the standard set of Osprey functions is also a UDF - things like `RegexMatch`, `JsonData`, or `DomainChopper`. Let's go over the basics of writing a custom UDF that you can use inside of your own Osprey rules.

## Structuring Custom UDFs

Inside of the `skywatch_plugins/src` directory, you'll find two things that we'll want to look at: the `udfs` directory and the `register_async_plugins.py` file. Custom UDFs that you write do not _need_ to go inside of the `udfs` directory, but placing them there (or within subdirectories in that directory) helps to keep things organized, and it is where the shipped UDFs live. Once you have written a UDF that you wish to use within your Osprey rules, you'll also need to register it in `register_async_plugins.py`.

Registration happens through the `register_udfs` hook. This is the only registration surface in this repository: the legacy sync `register_plugins.py` adaptor was deleted.

```py
# skywatch_plugins/src/register_async_plugins.py
@hookimpl_osprey_async
def register_udfs() -> Sequence[Type[UDFBase[Any, Any]]]:
    return [
        MyCustomUdf,
    ]
```

The snippet needs these imports: `hookimpl_osprey_async` from `osprey.async_worker.adaptor.plugin_manager`, `UDFBase` from `osprey.engine.udf.base`, and `Any`, `Sequence`, and `Type` from `typing`.

## Basic UDFs

UDFs that you implement will generally extend the existing `UDFBase` class, found in `osprey.engine.udf.base`. This base UDF implements basic input arguments (`ArgumentsBase`) and a `None` return type, and you may customize those to your choosing. For example, let's say that we want to write a simple UDF that checks if an input string contains a given phrase. We'll need to accept two arguments: the haystack and the needle. Let's extend the `ArgumentsBase` class so we can get those arguments.

```py
class TextContainsArguments(ArgumentsBase):
    needle: str
    """The string to search for within the haystack"""
    haystack: str
    """The string to search for the needle within"""
```

Place each docstring as a plain string literal directly under the annotated attribute. The argument docstrings are extracted from the AST to generate the SML stubs, so an indented or non-literal docstring loses its parameter docs.

Next, we'll implement the actual UDF. The code that runs when your Osprey rule calls a UDF lives inside the `execute` method of the `UDFBase` class. From within `execute`, you will have access to both the arguments passed to the UDF as well as the `ExecutionContext`. This context provides you with the state of the event that triggered this UDF, for example through `execution_context.get_data()`, `get_action_name()`, and `get_extracted_features()`. We won't need to worry about the `ExecutionContext` yet, but it's good to remember that it is there.

Let's go ahead and implement the `execute` method for this UDF we are making.

```py
# Create the UDF class, which extends UDFBase with the arguments class we created and the return type of a bool
class TextContains(UDFBase[TextContainsArguments, bool]):
    # Define the execute method
    def execute(self, execution_context: ExecutionContext, arguments: TextContainsArguments):
        escaped = re.escape(arguments.needle)

        pattern = rf'{escaped}'

        regex = re.compile(pattern)

        # Return a bool, whether or not the needle was found within the haystack
        return bool(regex.search(arguments.haystack))
```

At its simplest level, this does what we want: searches a given string for another specific string. If the string we are searching for is found, we return true and otherwise we return false.

> [!NOTE]
> The walkthrough above is illustrative. This repository already ships a registered `StringContains` UDF in `skywatch_plugins/src/udfs/string.py`, with the arguments `s`, `phrase`, `case_sensitive`, and `substrings`. Don't define a new UDF with a name that is already registered - read the shipped UDFs before naming yours.

We can now register this within `register_async_plugins.py` and use it within a SML rule.

```py
@hookimpl_osprey_async
def register_udfs() -> Sequence[Type[UDFBase[Any, Any]]]:
    return [
        MyCustomUdf,
        TextContains,
    ]
```

> [!NOTE]
> Function calls in SML must always use named arguments. For example, `TextContains("Sam", DisplayName)` is not valid. You must use `TextContains(needle="Sam", haystack=DisplayName)`.

```py
Import(
    rules=['models/base.sml'],
)

_NameContainsSam = TextContains(needle="Sam", haystack=DisplayName)

NameHasSamRule = Rule(
    when_all=[_NameContainsSam],
    description='Name contains Sam!',
)

WhenRules(
    rules_any=[NameHasSamRule],
    then=[LabelAdd(entity=UserId, label='is-sam')],
)
```

`LabelAdd` is an effect UDF from the engine standard library (`osprey_worker/src/osprey/engine/stdlib/udfs/labels.py`); an earlier draft of this guide called it `Label`, which is not a registered UDF. Declare every label a rule emits in the ruleset's `config/labels.yaml`.

## Optional Arguments and Default Values

After we deployed our new rule, we quickly discovered a problem. Not only were people who were _definitely_ named Sam getting labeled correctly, but there were also cases of people with names like "Samantha" getting labeled as well! Some users also quickly discovered they could simply change their display name to a lowercased `sam` to avoid getting labeled correctly. We'll need to modify our `TextContains` UDF to account for these issues.

Of course, we could simply modify the existing `execute` method to handle all of these cases with the needle, or we could create a whole new UDF like `TextContainsCaseInsensitive`, but that isn't all that great. What we really want is to optionally tell the `TextContains` UDF to search for substrings and to ignore casing. To do that, we can add some optional arguments to our `TextContainsArguments`.

```py
class TextContainsArguments(ArgumentsBase):
    needle: str
    """The string to search for within the haystack"""
    haystack: str
    """The string to search for the needle within"""

    case_insensitive: bool = False
    """If True, match the needle regardless of casing"""
    find_substrings: bool = False
    """Whether we want to find matches within substrings of the haystack, or if it needs to be an exact word"""
```

> [!NOTE]
> Similar to Pydantic models, you must always supply _some_ default value if you do not want to have to supply the parameter when calling the UDF, even for arguments that are typed as `Optional`.
> For example, if we used `case_insensitive: Optional[bool]`, we would get an error if we did not supply `case_insensitive` when calling the UDF. We would instead need to define it as
> `case_insensitive: Optional[bool] = None`.

Now that we have these arguments, we can modify our `execute` method to take them into consideration.

```py
class TextContains(UDFBase[TextContainsArguments, bool]):
    def execute(self, execution_context: ExecutionContext, arguments: TextContainsArguments):
        escaped = re.escape(arguments.needle)

        # A bare pattern finds the needle anywhere, including inside other words.
        if arguments.find_substrings:
            pattern = rf'{escaped}'
        else:
            # Otherwise, match the needle as a whole word.
            pattern = rf'\b{escaped}\b'

        # Define the flags for the regex search for case sensitivity
        flags = re.IGNORECASE if arguments.case_insensitive else 0

        regex = re.compile(pattern, flags)

        return bool(regex.search(arguments.haystack))
```

And now, we can update our Osprey rule to use these newly created arguments:

```py
Import(
    rules=['models/base.sml'],
)

_NameContainsSam = TextContains(
    needle="Sam",
    haystack=DisplayName,
    case_insensitive=True,
    # We do not need to supply the find_substrings argument since it was given a default value!
)

NameHasSamRule = Rule(
    when_all=[_NameContainsSam],
    description='Name contains Sam!',
)

WhenRules(
    rules_any=[NameHasSamRule],
    then=[LabelAdd(entity=UserId, label='is-sam')],
)
```

## Async Execution

For the majority of use cases, letting your UDFs execute synchronously is the way to go. However, there will be occasions where you instead want to, for example, perform a network request as part of your UDF. There is no sense letting that request block the rest of your UDFs from executing.

The engine offers two mechanisms:

- The class variable `execute_async = True` marks a `UDFBase` UDF as a candidate for the engine's thread-pool fallback. It is a hint, not a guarantee.
- The deployed async runtime in this repository prefers native async UDFs: extend `AsyncUDFBase` (from `osprey.async_worker.adaptor.interfaces`), implement `async def async_execute`, and set a class-level `timeout` in seconds. The executor wraps each execution in `asyncio.timeout(type(udf).timeout)`.

```py
# Modeled on ResolveShortenedUrls in skywatch_plugins/src/udfs/resolve_urls.py
class ResolveShortenedUrls(AsyncUDFBase[ResolveShortenedUrlsArguments, List[str]]):
    # Bounds the whole UDF across all input URLs.
    timeout = 30.0

    async def async_execute(
        self,
        execution_context: ExecutionContext,
        arguments: ResolveShortenedUrlsArguments,
    ) -> List[str]:
        ...
```

For I/O UDFs in this repository, prefer `AsyncUDFBase`. `skywatch_plugins/src/udfs/resolve_urls.py` is the reference implementation, and `skywatch_plugins/src/udfs/AGENTS.md` documents the timeout budget contract and the per-UDF executor strategies.

## Query UDFs

Query UDFs are a special type of UDF: instead of running inside rules, they are used in queries against stored execution results. A query UDF extends `QueryUdfBase` (also in `osprey.engine.udf.base`) and translates the query into ClickHouse syntax with `to_clickhouse_query()`. The deployed runtime uses ClickHouse for execution-result queries.

The engine ships query UDFs such as `DidDeclareVerdict`, `DidMutateLabel`, and `RegexMatch` in `osprey_worker/src/osprey/engine/query_language/udfs/`. The plugin ships `Regex` in `skywatch_plugins/src/udfs/query_udfs/regex.py`, which implements ClickHouse translation and is listed in `register_udfs()` in `register_async_plugins.py` alongside the regular UDFs. Start from those files when you need a new query UDF.

## Where to go next

- [docs/rules.md](../../rules.md) - the current rule-writing guide.
- [Writing Rules](WRITING_RULES.md) - companion draft on rule structure and models.
- [skywatch_plugins/README.md](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/README.md) - plugin developer setup. Run the plugin tests with `uv run pytest skywatch_plugins/tests -q`.
- [skywatch_plugins/src/udfs/AGENTS.md](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/udfs/AGENTS.md) - plugin UDF contracts, including the argument-docstring AST rules and the timeout budget contract.
