// Copyright Epic Games, Inc. All Rights Reserved.

#pragma once

#include "CoreMinimal.h"
#include "UObject/Object.h"

#include "UrbPackageAsset.generated.h"

/**
 * Record of one imported .urb package.
 *
 * Dropping a package creates this asset in the folder it was dropped on, next to
 * the skeletal meshes and AnimSequences that were built from it.  It keeps the
 * original path so the package can be inspected or re-imported later.
 */
UCLASS(BlueprintType, hidecategories = Object)
class UUrbPackageAsset : public UObject
{
	GENERATED_BODY()

public:
	/** Absolute path of the .urb file this asset was imported from. */
	UPROPERTY(VisibleAnywhere, BlueprintReadOnly, Category = "Universal Rig Bridge")
	FString SourcePath;

	/** Package path the generated assets were created in. */
	UPROPERTY(VisibleAnywhere, BlueprintReadOnly, Category = "Universal Rig Bridge")
	FString DestinationPath;

	/** Name recorded in the package manifest. */
	UPROPERTY(VisibleAnywhere, BlueprintReadOnly, Category = "Universal Rig Bridge")
	FString PackageName;

	/** Skeletal meshes and AnimSequences produced by the import. */
	UPROPERTY(VisibleAnywhere, BlueprintReadOnly, Category = "Universal Rig Bridge")
	TArray<FSoftObjectPath> ImportedAssets;

	/** Skeletons that received the imported animations. */
	UPROPERTY(VisibleAnywhere, BlueprintReadOnly, Category = "Universal Rig Bridge")
	TArray<FString> Skeletons;

	/** True when every clip was written and verified. */
	UPROPERTY(VisibleAnywhere, BlueprintReadOnly, Category = "Universal Rig Bridge")
	bool ImportSucceeded = false;
};
